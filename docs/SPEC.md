# 规格契约 · `escape_room_rank`

本文档规定实景密室剧本精排与题材打散拼车时效重排系统（`escape_room_rank`）的数据结构契约、数学公式、数值容限、状态传播约定与退化原因码表。

## 1. 模块依赖拓扑（DAG）

```text
escape_rank_registry  (版本注册与 SQLite WAL)
         │  (edition_id, config_hash)
         ▼
    pipeline.py  ──► room_thrill_scorer     (特征打分 / 稳定 Softmax / 温度校准 / OOD 拒识)
                 ──► carpool_gap_urgency    (半开预约窗 / 规则优先级仲裁 / 缺一提权缓存)
                 ──► repeat_play_penalizer  (Z-Score 融合 / IPS 位置纠偏 / 曝光衰减)
                 ──► theme_sliding_spread   (五题材滑动窗口 MMR / 安全 NDCG 与 ILD)
                 ──► gm_slot_quota          (Decimal Hamilton 最大余额分配 / GM 冲突过滤)
                 ──► escape_rerank_trace    (SQLite WAL 轨迹落盘 / 反事实消融对比)
```

各领域子包之间无环且禁止穿透导入私有实现，所有编排均通过各子包 `__init__.py`、`contracts.py` 与 `service.py` 公开接口完成。`final_board/` 是叠加在该 DAG 之上的终榜编排层（见第 5 节），复用 M2/M3/M6/M7 的公开服务，不被领域子包反向依赖。

## 2. 核心数学定义与数值容限

1. **稳定化 Softmax 与 LogSumExp（M1 `room_thrill_scorer`）**
   - 给定温度系数 $T > 0$ 与原始 Logits $z_1, \dots, z_n$：
     $$m = \max_i (z_i / T), \quad p_i = \frac{\exp(z_i / T - m)}{\sum_j \exp(z_j / T - m)}$$
   - 误差容限：在 $z_i \in [-500, +500]$ 范围内，与 `Decimal` 高精度参考实现逐元素绝对误差 `< 1e-6`。
2. **温度校准与 OOD 拒识（M1 `room_thrill_scorer`）**
   - 校准概率 $\hat{q}_i = \sigma(z_i / T)$，网格搜索最小化验证集二元负对数似然得到 $T$。
   - 特征白化距离 $d_{\text{ood}}(x) = \sqrt{\frac{1}{5}\sum_{k=1}^5 \left(\frac{x_k - \mu_k}{\sigma_k}\right)^2}$，当 $d_{\text{ood}} > \tau_{\text{dist}}$ 或字段违背人数/时长正值域时触发 `OOD_REJECTED`。
3. **半开预约窗与拼车缺一提权（M2 `carpool_gap_urgency`）**
   - 预约窗定义：`open_ts <= query_ts < kickoff_ts`，在 `query_ts == kickoff_ts` 处立刻锁场返回 `OUTSIDE_WINDOW`。
   - 缺一提权衰减：`boost = needs_one_boost * exp(-0.5 * minutes_left / urgent_minutes)`。
4. **IPS 逆倾向纠偏与尺度不变融合（M5 `repeat_play_penalizer`）**
   - 位置检查倾向：`p(pos) = max(ips_clip_min, pos ** (-0.72))`，纠偏点击信号 `ctr_ips = ctr / p(pos)`。
   - 每一路（`thrill_signal`、`carpool_signal`、`ctr_ips`）单独做总体标准差 Z-Score 归一化后按权重 `(0.50, 0.30, 0.20)` 求和并扣除曝光疲劳惩罚项。
5. **五题材滑动窗口 MMR 与安全指标（M3 `theme_sliding_spread`）**
   - 支持题材：`Horror`、`Mystery`、`Mechanism`、`Emotional`、`SciFi`。
   - 目标函数：$\text{MMR}(c) = \lambda \cdot \tilde{u}(c) - (1 - \lambda) \max_{s \in S} \text{sim}(c, s) - 0.45 \cdot \mathbb{I}[\text{theme}(c) \in W_{L-1}]$。
   - 若候选为空返回 `EMPTY_CANDIDATES`，若所有候选 `relevance_label == 0` 返回 `ZERO_RELEVANCE_SET` 且 `ndcg_at_k = 0.0`。
6. **Hamilton 最大余额分配（M4 `gm_slot_quota`）**
   - 使用 `Decimal` 计算配额 $q_b = \frac{w_b}{\sum w} \cdot N$，先取 $\lfloor q_b \rfloor$ 再按余数降序补齐，保证 $\sum_b a_b = \min(N, \sum_b \text{cap}_b)$ 严格守恒。

## 3. 版本传播与缓存失效约定

- 每次 `escape_rank_registry` 发布（`publish_update`）或回滚（`rollback`）策略时，基于规范化参数 JSON 计算 16 位 SHA-256 指纹 `config_hash` 并递增 `version_seq`。
- 若请求携带的 `expected_version_seq` 与当前激活版本不一致，抛出 `STALE_POLICY_REJECTED`（HTTP 409）。
- 下游 `carpool_gap_urgency`、`theme_sliding_spread`、`gm_slot_quota` 均以 `(edition_id, config_hash, ...)` 作为缓存键，在 `sync_policy` 检测到版本变化时立即清空缓存并记入审计轨迹。

## 4. 退化状态码清单

| 状态码 | 含义 | 触发模块 |
|---|---|---|
| `OK` | 正常通过评分、窗口或指标校验 | 全模块 |
| `OOD_REJECTED` | 密室特征越界或距离超阈值，禁止推荐 | M1 `room_thrill_scorer` |
| `OUTSIDE_WINDOW` | 未到开售或已到 `kickoff_ts` 锁场时刻 | M2 `carpool_gap_urgency` |
| `MAINTENANCE_LOCK` | 道具检修锁定，最高优先级阻断 | M2 `carpool_gap_urgency` |
| `NO_GM_HOLD` | 缺少主持人排班，阻断公开拼车 | M2 `carpool_gap_urgency` |
| `VIP_LOCKOUT` | 包场锁定，不参与散客拼车 | M2 `carpool_gap_urgency` |
| `NEEDS_ONE_BOOST` | 临开场且刚好满足成团人数缺口，触发提权 | M2 `carpool_gap_urgency` |
| `REPEAT_FATIGUE_SUPPRESSED` | 近期玩过或高频曝光触发疲劳抑制 | M5 `repeat_play_penalizer` |
| `EMPTY_CANDIDATES` | 候选池为空，安全返回零指标 | M3 `theme_sliding_spread` |
| `ZERO_RELEVANCE_SET` | 候选池相关度全为零，避免 `IDCG=0` 除零 | M3 `theme_sliding_spread` |
| `STALE_POLICY_REJECTED` | 乐观锁版本号过期，拒绝写入 | M6 `escape_rank_registry` |
| `FINAL_BOARD_PUBLISHED` | 已发榜基线场次的主持安排被原样保留 | M8 `final_board` |
| `URGENT_ARRANGED` | 临开场缺一提权拼车在关约前完成主持安排 | M8 `final_board` |
| `GM_SLOT_CONFLICT` / `CROSS_BATCH_GM_CONFLICT` | 同一主持同段时间冲突，系统给出最小补位范围（跨批次占用单独标记） | M8 `final_board` |
| `GM_WITHDRAWN` | 主持临时撤档，名下在榜场次进入撤场墓碑 | M8 `final_board` |
| `STALE_SCHEDULE_REJECTED` | 晚到的旧排班数据版本/时间戳旧于当前状态，整体或条目被拒，不得复活已撤场次 | M8 `final_board` |
| `SUBSTITUTE_FILL` | 门店配额仍有余额且存在合格空闲候补主持，撤场场次已补齐 | M8 `final_board` |
| `BRANCH_QUOTA_EXHAUSTED` | 门店配额已满，撤场场次无法补位，保持 `WITHDRAWN` | M8 `final_board` |
| `NO_SUITABLE_SUBSTITUTE` | 无同店/同题材合格且档期空闲的候补主持，撤场场次保持 `WITHDRAWN` | M8 `final_board` |
| `BATCH_DUPLICATE_SKIPPED` | 同场次已在榜，重复批次发布不覆盖既有承诺安排 | M8 `final_board` |

## 5. 终榜主持编排与补位审计契约（M8 `final_board`）

`final_board` 是位于各领域子包之上的有状态编排层（`contracts.py` / `ledger.py` / `planner.py` / `service.py` / `scenario.py`），只通过公开接口复用 M2、M3、M6、M7，不反向被领域子包依赖。

1. **时间区间与冲突**：场次占用区间为半开 `[kickoff_ts, kickoff_ts + duration_minutes*60)`；`GmScheduleLedger` 以 `threading.RLock` + 检查-提交原子原语维护每个主持的已提交区间，端点相接（`end == start`）不算冲突。`FinalBoardService` 的全部变更操作持有同一把状态锁，因此两个批次经多线程并发 `publish_batch` 后，任一主持在重叠时段至多属于一个场次。
2. **最小挪动原则**：`published_board` 基线先入台账并标记 `PUBLISHED_KEPT`；冲突仲裁只改派无法使用首选主持的新到场次（`ReplacementScopeItem`），绝不驱逐已提交/已发榜安排。`displacement.published_kept_unmoved` 与 `published_moved` 给出挪动计数；同批次重复 `batch_id` 幂等回放。
3. **补位范围由系统决定**：首选主持不可用时（重叠、撤档、资格不符），在「在职 + 覆盖门店/可服务门店 + 题材合格 + 区间空闲」的候补集合中按 `fit = rating + 0.25*同店 + 0.15*题材匹配` 降序、`gm_id` 升序确定性选择；输出完整 `replacement_scope`（含 `from_gm_id`、`to_gm_id`、`trigger`、占用场次与适配分）。
4. **撤档与旧排班防护**：`withdraw_gm` 先将主持置为 inactive、释放其区间，并对名下每个在榜场次写入 `_Tombstone`（含 `withdrawal_revision`/`event_ts`）。晚到 `ScheduleRoster` 当 `revision < state_revision` 或 `as_of_ts < last_state_ts` 时判 `STALE_SCHEDULE_REJECTED`，整单不落状态；非陈旧载荷仍逐行过墓碑/ inactive 主持守卫。任何 roster 摄入都不修改权威终榜，故 `resurrected_session_ids` 恒为空。
5. **配额与补齐**：撤场释放门店占用后，仅当该 branch `active_used < quota` 且存在合格空闲候补时自动 `WITHDRAWAL_REFILL`；否则场次保持 `WITHDRAWN` 并在 `withdrawal_results.unresolved` 给出 `BRANCH_QUOTA_EXHAUSTED` 或 `NO_SUITABLE_SUBSTITUTE`。
6. **审计重算**：`recompute_theme_audit` 以补位后 `ON_BOARD` 行按 `(rank, session_id)` 的终榜顺序构造 `ThemeCandidate`，重算终榜顺序指标、raw 基线与 MMR 复排指标及增益，并经 `EscapeRerankTraceService.record_trace` 落盘（`ranked_session_ids` 恰为补位后终榜 ID 序列）。
7. **硬不变量自检** `invariants.ok` 要求：`gm_time_conflicts == 0`、无 `quota_violations`、无 inactive 主持仍在榜、紧急拼车无未安排、无未补位墓碑场次被复活。
