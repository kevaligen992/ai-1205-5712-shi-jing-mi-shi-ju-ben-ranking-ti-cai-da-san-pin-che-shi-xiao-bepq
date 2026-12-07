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

各领域子包之间无环且禁止穿透导入私有实现，所有编排均通过各子包 `__init__.py`、`contracts.py` 与 `service.py` 公开接口完成。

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
