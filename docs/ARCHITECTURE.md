# 架构与核心设计 · escape_room_rank — 实景密室剧本精排与题材打散拼车时效重排系统

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：结合玩家恐怖承受度与人数匹配的温度校准打分、半开预约窗与拼车缺一提权、五题材滑动窗口 MMR 多样性重排、Hamilton 最大余额法门店/GM 席位守恒分配、IPS 逆倾向去偏与策略版本哈希缓存失效。
- **业务场景**：周末实景密室门店排期与推荐引擎工程师在离线基准、退化数据与热更新策略下验证终排单质量、席位守恒与版本传播一致性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `恐怖匹配与校准评分` | 计算玩家恐怖承受度、人数契合与温度校准概率，并拒识 OOD 异常剧本 | `src/escape_room_rank/room_thrill_scorer/contracts.py` `src/escape_room_rank/room_thrill_scorer/thrill_model.py` `src/escape_room_rank/room_thrill_scorer/service.py` | `tests/test_room_thrill_scorer.py` |
| `拼车缺一时效与仲裁` | 校验半开锁场区间、裁决多规则优先级并计算临开场缺一提权 | `src/escape_room_rank/carpool_gap_urgency/contracts.py` `src/escape_room_rank/carpool_gap_urgency/gap_urgency.py` `src/escape_room_rank/carpool_gap_urgency/service.py` | `tests/test_carpool_gap_urgency.py` |
| `题材滑动窗口打散` | 对 Horror/Mystery/Mechanism/Emotional/SciFi 执行滑动窗口 MMR 重排并算安全指标 | `src/escape_room_rank/theme_sliding_spread/contracts.py` `src/escape_room_rank/theme_sliding_spread/theme_diversifier.py` `src/escape_room_rank/theme_sliding_spread/service.py` | `tests/test_theme_sliding_spread.py` |
| `门店与主持人配额守恒` | 按 Hamilton 最大余额法分配门店名额并校验同 GM 档期不冲突 | `src/escape_room_rank/gm_slot_quota/contracts.py` `src/escape_room_rank/gm_slot_quota/gm_allocator.py` `src/escape_room_rank/gm_slot_quota/service.py` | `tests/test_gm_slot_quota.py` |
| `曝光疲劳与 IPS 去偏` | 对异构召回分执行 Z-Score 归一化、位置逆倾向纠偏与重玩衰减 | `src/escape_room_rank/repeat_play_penalizer/contracts.py` `src/escape_room_rank/repeat_play_penalizer/fatigue_debiase.py` `src/escape_room_rank/repeat_play_penalizer/service.py` | `tests/test_repeat_play_penalizer.py` |
| `策略版本与失效传播` | 在 SQLite WAL 维护版本与哈希，乐观锁发布或回滚并触发下游缓存失效 | `src/escape_room_rank/escape_rank_registry/contracts.py` `src/escape_room_rank/escape_rank_registry/rank_wal.py` `src/escape_room_rank/escape_rank_registry/service.py` | `tests/test_escape_rank_registry.py` |
| `重排轨迹与消融审计` | 持久化每次终排单轨迹、理由码分布与原序对比消融增量 | `src/escape_room_rank/escape_rerank_trace/contracts.py` `src/escape_room_rank/escape_rerank_trace/rerank_vault.py` `src/escape_room_rank/escape_rerank_trace/service.py` | `tests/test_escape_rerank_trace.py` |
| `周末终榜主持编排` | 已发榜最小挪动、缺一提权关约前安排、冲突补位范围裁决、并发批次 GM 档期锁、撤档墓碑与旧排班拒绝、配额候补补齐、补位后题材增益审计重算 | `src/escape_room_rank/final_board/contracts.py` `ledger.py` `planner.py` `service.py` `scenario.py` | `tests/test_final_board.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 极端评分 Logits 达到 ±500：减去最大值 `max(x)` 计算稳定 Softmax 与 LogSumExp | `src/escape_room_rank/room_thrill_scorer/thrill_model.py:34` | `tests/test_room_thrill_scorer.py::TestRoomThrillScorer::test_extreme_logits_softmax_stability` |
| INV-02 | 异常越界剧本特征获高概率放行：温度缩放降低 ECE 并结合特征距离与自由能阈值拒识 | `src/escape_room_rank/room_thrill_scorer/thrill_model.py:167` | `tests/test_room_thrill_scorer.py::TestRoomThrillScorer::test_temperature_calibration_and_ood_rejection` |
| INV-03 | 整点锁场时刻边界归属重叠：采用半开区间 `[open_ts, kickoff_ts)` 判定边界 | `src/escape_room_rank/carpool_gap_urgency/gap_urgency.py:23` | `tests/test_carpool_gap_urgency.py::TestCarpoolGapUrgency::test_half_open_kickoff_window_boundaries` |
| INV-04 | 停服维护与早鸟提权规则同命中：基于显式优先级表排序裁决并输出被覆盖规则清单 | `src/escape_room_rank/carpool_gap_urgency/gap_urgency.py:32` | `tests/test_carpool_gap_urgency.py::TestCarpoolGapUrgency::test_rule_priority_order_invariance` |
| INV-05 | 空候选集或全零相关度场次：返回 `EMPTY_CANDIDATES` / `ZERO_RELEVANCE_SET` 状态码与 `0.0` | `src/escape_room_rank/theme_sliding_spread/theme_diversifier.py:35` | `tests/test_theme_sliding_spread.py::TestThemeSlidingSpread::test_empty_and_zero_relevance_metrics_safe` |
| INV-06 | 多门店周末场次配额舍入漂移：使用 `Decimal` 精度 Hamilton 最大余额法守恒分配 | `src/escape_room_rank/gm_slot_quota/gm_allocator.py:13` | `tests/test_gm_slot_quota.py::TestGmSlotQuota::test_hamilton_largest_remainder_conservation` |
| INV-07 | 异构召回分直接相加与首屏位置偏置：各路独立 Z-Score 归一化并结合 IPS 逆倾向加权纠偏 | `src/escape_room_rank/repeat_play_penalizer/fatigue_debiase.py:61` | `tests/test_repeat_play_penalizer.py::TestRepeatPlayPenalizer::test_ips_debiasing_and_scale_invariant_fusion` |
| INV-08 | 更新题材窗口或提权参数后复用旧缓存：发布版号生成 `(edition_id, config_hash)` 并同步清空下游缓存 | `src/escape_room_rank/escape_rank_registry/rank_wal.py:182` | `tests/test_escape_rank_registry.py::TestEscapeRankRegistry::test_policy_edition_hash_invalidates_caches` |
