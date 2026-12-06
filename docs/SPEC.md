# 系统契约与架构规范（SPEC）

## 1. 业务目标与主链路

本系统处理「观众博物馆临展候选列表 + 展厅实时客流 + 闭展倒计时」输入，输出兼顾预约转化率、消防限流合规、题材滑动窗打散、**同一展厅相邻两位不得连续堆叠的厅位打散**、**展厅实时拥挤达到有效限流上限九成时同厅候补展降级让位**与临闭展/新展冷启保量的终排清单，并把终排厅位分布同步写入可对账台账。

```
Visitor + Candidates (JSON)
   │
   ▼
[M1] gallery_feature_pack      ── 掩码对齐历史序列、脏值清洗、空候选安全封装
   │ (PackedExhibitVector[])
   ▼
[M2] booking_ctr_scorer        ── 数值稳定 Sigmoid/Softmax、温度缩放校准与拒识
   │ (CtrBatchScoreReport)
   ├──────────────────────────────────────────┐
   ▼                                          │
[M3] crowd_cap_arbiter  ◄── [M6] curator_quota_book (SQLite WAL 乐观锁版本 + Hamilton 配额)
   │ (CrowdArbitrationSummary: P0/P1/P2/P3 硬拦截 + P3_HALL_CROWD_YIELD_DEMOTE 九成让位)
   ▼                                          │
[M4] theme_window_mixer ◄─────────────────────┘
   │ (ThemeMixReport: 异构渠道校准 + 题材滑动窗打散 + 配额桶约束)
   ▼
[M5] closing_decay_boost       ── 闭展倒计时半衰期加权 + 新展冷启保量 + 保滑动窗 + 厅位相邻去堆叠
   │ (ClosingScheduleResult: hall_adjacency_violations / hall_distribution)
   ▼
[M7] visit_rank_recorder       ── 7 项不变量对账（含 hall_adjacency_no_consecutive_stack）
                                    + 厅位分布/让位谱系落盘 SQLite WAL + 原子 JSON 导出
```

**厅位调度两条硬/软语义**：

1. **相邻不同厅（硬约束，可行时必须满足）**：终排任意相邻两位 `hall_id` 必须不同。M5 以题材滑动窗贪心为得分最优基底，再用确定性局部交换/插入修复消除同厅连排；若厅位多重集在数学上不可排列（如全部展项同厅，最大厅计数 `> ceil(N/2)`），安全降级并在台账中如实记录不可避免的连排数，不崩溃、不误判。
2. **九成拥挤让位（安全降级，不做配额拉平）**：当 `hall_live_visitors / effective_hall_cap >= hall_crowd_yield_threshold`（默认 `0.9`，可由 M6 策略配置）时，M3 新规则 `P3_HALL_CROWD_YIELD_DEMOTE`（优先级 70，介于 P3 硬否决 75 与 P4 策展置顶 60 之间）对该厅全部在选展项施加 `hall_yield_score_multiplier`（默认 `0.6`）的降级乘子；高转化热厅的强展项仍保留在终排（不强行拉平各厅配额、不牺牲预约率），但该厅低分展项会在 M4 选槽中沉入 `overflow_items`（候补），由 M7 记录为 `hall_waitlist_yielded_ids`。P0/P1/P2/P3 硬否决优先级始终高于该让位规则。

## 2. 模块依赖 DAG 约束

- `core/gallery_wal_db.py`：独立基础设施层（WAL 连接管理、建表、`write_json_atomic`），不依赖 M1..M7。
- 业务模块依赖边严格无环：`M2 -> M1`、`M3 -> {M2, M6}`、`M4 -> {M3, M6}`、`M5 -> M4`、`M7 -> {M5, M6}`。
- 跨模块导入仅允许引用公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止直接穿透同级模块的内部引擎实现文件。

## 3. 核心数据结构与字段字典

### 3.1 观众上下文（`VisitorContext`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `visitor_id` | `str` | 观众唯一标识 |
| `preferred_themes` | `tuple[str, ...]` | 显式偏好题材（`calligraphy`/`bronze`/`ceramic`/`digital_art`） |
| `recent_theme_history` | `tuple[str, ...]` | 历史观展题材变长序列 |
| `recent_dwell_minutes` | `tuple[float, ...]` | 对应历史观展停留时长（分钟） |
| `max_walk_minutes` | `float` | 观众可接受步行耗时上限（分钟） |
| `is_member` | `bool` | 是否为博物馆会员（影响预约制特展匹配度） |
| `party_size` | `int` | 同行人数（参与展厅剩余承载安全缓冲校验） |

### 3.2 临展候选（`ExhibitCandidate`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `exhibit_id` | `str` | 临展唯一编号（空值将被 M1 拦截并记入 `dropped_invalid_ids`） |
| `theme` | `str` | 题材类别（自动归并同义别名如 `porcelain -> ceramic`） |
| `hall_id` | `str` | 所在展厅编号，用于匹配 M6 实时限流配置 |
| `recall_channel` | `str` | 召回渠道（`editorial`/`collaborative`/`spatial_nearby`/`closing_alert`） |
| `channel_raw_score` | `float \| None` | 渠道原始异构分（各渠道量纲不同，由 M4 统一校准至 `[0, 1]`） |
| `historical_ctr` / `booking_rate` | `float \| None` | 历史点击率与预约转化率 |
| `days_to_close` | `float` | 距离闭展剩余天数（`<= 0` 由 M3 硬拦截） |
| `days_since_open` / `daily_impressions` | `float` / `int` | 开馆天数与日均曝光量（驱动 M5 新展冷启保量曲线） |
| `hall_live_visitors` / `hall_capacity` | `int` | 实时在厅人数与物理容量 |
| `is_emergency_closed` | `bool` | 紧急闭厅检修标记（最高优先级 `P0` 拦截） |
| `curator_priority_tier` | `int` | 策展置顶等级（`>= 2` 触发 `P4` 提权，但不可覆盖 `P0/P1/P2/P3` 安全拦截） |

### 3.3 SQLite WAL 持久化表结构

- `quota_policies`：保存当前生效策略（`policy_id`、`version`、`total_slots`、`window_size`、`max_per_theme_in_window`、`hall_caps_json`、`theme_weights_json`、`crowd_yield_threshold`（默认 0.9）、`hall_yield_score_multiplier`（默认 0.6）、`hall_adjacency_required`（默认 1）），通过 `WHERE policy_id=? AND version=?` 原子 CAS 更新防止并发覆盖；旧库启动时幂等 `ALTER TABLE ADD COLUMN` 补齐厅位调度列。
- `quota_revisions`：记录每次策略版本升级的 `from_version -> to_version` 快照与操作人审计。
- `rank_ledgers`：持久化终排批次结果、策略版本号、对账检查明细（`quota_report_json` 内新增 `hall_adjacency_violations`、`hall_adjacency_preserved`、`hall_distribution`（每厅 `selected_count/positions/policy_cap/effective_hall_cap/live_visitors_peak/occupancy_ratio_peak/at_yield_threshold`）、`hall_yield_threshold`、`hall_yield_demoted_ids`、`hall_waitlist_yielded_ids`）与原子导出路径。

## 4. 对账不变量清单（M7）

1. `policy_version_lineage`：终排清单全部展项、调度结果与配额分配的版本号与 M6 当前版本严格一致。
2. `unique_exhibits`：终排清单中无重复 `exhibit_id`。
3. `quota_conservation_sum`：Hamilton 分摊后的整数坑位总和严格等于 `policy.total_slots`（`conservation_delta == 0`）。
4. `slot_capacity_bound`：输出展项数不超过 `policy.total_slots`。
5. `finite_scores_and_positions`：全部最终得分有限（无 `NaN`/`Inf`）且排位严格连续 `1..N`。
6. `sliding_window_theme_diversity`：在候选包含多种题材时，任意长度为 `window_size` 的连续窗口内同一题材不超过 `max_per_theme_in_window`。
7. `hall_adjacency_no_consecutive_stack`：终排任意相邻两位不得同厅（`count_adjacent_hall_violations == 0`）。若厅位多重集本身不可排列（最大厅计数 `> ceil(N/2)`，例如全部展项同厅），判定为「不可避免连排」并通过检查，台账 `detail` 记录不可避免对数；若厅位可行却仍残留连排则检查失败、`all_passed=false`。同一份 `hall_distribution`（每厅入选数、排位、有效限流上限、峰值在厅人数/占用率、是否越过九成让位线）随 `quota_report_json` 落盘并经 `GET /api/ledgers/<batch_id>` 交付。

## 5. 版本换版即时收敛与入口交付

- 每次 `MuseumRankPipeline.run_rerank` 与 `POST /api/rerank` 都从 M6 WAL 读取**当前生效策略**（含下调后的 `hall_caps` 与 `version`），M3 裁决、M4 选槽、M5 厅位重排、M7 台账全部携带同一新版本号；策展台账下调展厅限流上限并 CAS 换版（如 `hall_south_digital: 220 -> 160`，实时 145 人对应占用率 `65.9% -> 90.6%`）后，下一次终排即按新上限与九成让位规则即时收敛，无需重启或清缓存。
- 终排厅位分布由既有两个入口交付：排序入口 `POST /api/rerank`（响应顶层 `hall_distribution` 与 `schedule.hall_distribution`）与对账台账入口 `GET /api/ledgers/<batch_id>`；配额入口 `GET /api/quota` 额外返回 `hall_scheduling`（阈值/乘子/相邻约束开关）与最近一条台账的 `latest_hall_distribution`，`POST /api/quota/update` 与 CLI `update-quota --crowd-yield-threshold/--yield-score-multiplier/--hall-adjacency[=false]` 可调整厅位调度策略并受乐观锁版本保护（陈旧版本 HTTP 409 / CLI 退出码 2）。
- 设计取舍：厅位约束只作用于**顺序重排与安全降级评分**，不按厅强行拉平 Hamilton 配额，因此高转化热厅的强展项保留曝光与预约率，拥堵通过「相邻打散 + 九成候补让位 + 超限硬否决」三层机制消解。
