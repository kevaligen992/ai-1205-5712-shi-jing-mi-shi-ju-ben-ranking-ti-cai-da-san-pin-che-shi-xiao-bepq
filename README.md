> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# escape_room_rank — 实景密室剧本精排与题材打散拼车时效重排系统

纯 Python 3.11 标准库实现的周末实景密室候选场次精排、拼车缺一提权、题材滑动窗口打散、门店/GM 配额守恒与策略版本热更新服务。

## 目录结构

- `configs/escape_policy.json`：默认温度校准、题材打散窗口、拼车缺一提权与门店配额配置
- `src/escape_room_rank/core/`：SQLite WAL 存储、只读挂载临时目录回退、原子 JSON 写入与错误码
- `src/escape_room_rank/room_thrill_scorer/`：恐怖承受度/人数匹配、稳定 Softmax、温度校准与 OOD 拒识
- `src/escape_room_rank/carpool_gap_urgency/`：半开预约窗 `[open_ts, kickoff_ts)`、规则优先级仲裁与缺一提权
- `src/escape_room_rank/theme_sliding_spread/`：五题材滑动窗口 MMR 重排与空集合安全 NDCG/ILD
- `src/escape_room_rank/gm_slot_quota/`：Decimal Hamilton 最大余额分配与同 GM 档期冲突剔除
- `src/escape_room_rank/repeat_play_penalizer/`：Z-Score 多路校准、IPS 位置去偏与曝光疲劳衰减
- `src/escape_room_rank/escape_rank_registry/`：SQLite WAL 版本注册表、乐观锁发布/回滚与下游缓存失效
- `src/escape_room_rank/escape_rerank_trace/`：重排轨迹审计、反事实消融增量统计与快照导出
- `src/escape_room_rank/final_board/`：周末终榜主持编排——已发榜保留、缺一提权拼车关约前安排、跨批次同主持档期锁、撤档墓碑与旧排班防护、配额候补补位、补位后题材增益审计重算
- `src/escape_room_rank/pipeline.py`、`cli.py`、`server.py`：端到端管线、命令行与标准库 HTTP API
- `sample_data/`：常规周末场次、退化异常场次与策略发布回滚样例

## 快速运行

### 运行单元测试（零第三方依赖）

```bash
python3 -m unittest discover -s tests -v
```

### 运行 CLI 演示

```bash
PYTHONPATH=src python3 -m escape_room_rank.cli demo
PYTHONPATH=src python3 -m escape_room_rank.cli degraded
PYTHONPATH=src python3 -m escape_room_rank.cli policy-rollout
# 周末终榜事件脚本：缺一提权拼车安排 + 两批并发档期冲突 + 撤档/旧排班防护 + 候补补齐 + 审计重算
PYTHONPATH=src python3 -m escape_room_rank.cli final-board
PYTHONPATH=src python3 -m escape_room_rank.cli final-board /path/to/final_board_scenario.json
```

`final-board` 默认加载 `sample_data/weekend_final_board.json`，完整复现题述时间线并输出：

- `final_board`：带 `gm_id` / `assignment_role`（`PUBLISHED_KEPT`、`URGENT_ARRANGED`、`CONFLICT_REASSIGNED`、`WITHDRAWAL_REFILL`）的终榜行；
- `replacement_scope`：系统决定的最小补位范围（含冲突占用场次与候补适配分）；
- `batch_results`：两批并发出榜回执，共享同一把主持档期台账锁，同主持同段时间绝不跨批双占；
- `withdrawal_results` / `late_roster_results`：撤档补齐结果与晚到旧排班的 `STALE_SCHEDULE_REJECTED` 防护；
- `displacement` / `quota_snapshot` / `invariants`：已发榜场次保留数、门店配额占用与全部硬不变量自检；
- `theme_spread_audit`：以补位后的终榜为基准重算的 NDCG/ILD 与题材打散增益，并写入轨迹库（可经 `GET /api/v1/escape/traces` 查看）。

也可在 Python 中直接使用有状态协调器 `FinalBoardService`（`publish_batch` / `withdraw_gm` / `ingest_roster` / `recompute_theme_audit`），或一次性运行 `run_final_board_scenario(scenario_dict_or_path)`；`EscapeRankPipeline.publish_final_board(scenario)` 与顶层 `publish_weekend_final_board` 为等价入口。

### 启动 HTTP 服务或 Docker Compose

```bash
PYTHONPATH=src python3 -m escape_room_rank.server --host 0.0.0.0 --port 8000
# 或使用容器编排（宿主机映射端口 18612）
docker compose up --build
```

主要接口：

- `GET /healthz`：健康检查与当前激活策略指纹
- `GET /routes`：全部业务路由索引
- `POST /api/v1/escape/rank`：执行六阶段周末场次终排单计算并写入轨迹
- `POST /api/v1/escape/final-board`：出具带主持安排的周末终榜（并发批次、撤档补位、旧排班防护与补位后审计重算，请求体为终榜事件脚本）
- `POST /api/v1/escape/policy/publish`：发布新策略版本并自动失效下游模块缓存
- `POST /api/v1/escape/policy/rollback`：回滚至历史策略版本
- `GET /api/v1/escape/traces`：查看审计轨迹与消融对比摘要
