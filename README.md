> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 博物馆临展推荐精排与题材打散展期时效重排（`exhibit_feed_rank`）

面向大型博物馆临展推荐场景的纯 Python 3.11 标准库后端排序服务与命令行引擎。输入观众上下文、临展多路候选集及展厅实时客流状态，输出兼顾预约转化、展厅限流安全裁决、书画/青铜/陶瓷/数字艺术题材滑动窗打散与临闭展/新展冷启时效加权的终排单，并在 SQLite WAL 中落盘可对账台账。

## 核心特性

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`http.server`、`argparse`、`math`、`json`、`unittest`），无需 `pip`/`uv` 联网装包，原生兼容 Apple Silicon (`arm64`) 与 `x86_64`。
- **7 个物理独立领域子包**：严格遵循无环依赖图（DAG），跨模块仅通过公开 `contracts.py` / `service.py` / `__init__.py` 门面衔接。
- **厅位连排消解与九成拥挤让位**：终排在题材滑动窗之外额外强制「同一展厅相邻两位不得连续堆叠」（题材最优贪心基底 + 确定性修复 + 有界联合 DFS，不可行多重集安全降级并如实记账）；展厅实时占用达到有效限流上限九成（`hall_scheduling.crowd_yield_threshold=0.9`，可经配额入口换版调整）时，M3 `P3_HALL_CROWD_YIELD_DEMOTE` 对同厅展项降级，低分同厅候补展沉入 overflow 并记录 `hall_waitlist_yielded_ids`；不强行拉平各厅配额，高转化热厅强展项保留排位。
- **终排厅位分布即时收敛与台账交付**：策展台账下调展厅限流上限并 CAS 换版后，下一次 `/api/rerank` / CLI `rerank` 即时按新版本重算；每厅入选数、排位、有效上限、峰值占用率与九成让位标记随 `hall_distribution` 同步写入 SQLite WAL `rank_ledgers` 对账报告（新增第 7 项不变量 `hall_adjacency_no_consecutive_stack`），并由 `/api/rerank`、`/api/ledgers/<batch_id>` 与 `/api/quota` 的 `latest_hall_distribution` 交付。
- **跨模块策略版本传播**：`curator_quota_book`（M6）在 SQLite WAL 中维护乐观锁配额版本，修改展厅客流上限与题材权重后，新版本号自动传播至 `crowd_cap_arbiter`（M3）、`theme_window_mixer`（M4）、`closing_decay_boost`（M5）与 `visit_rank_recorder`（M7）对账台账。
- **全链路防御性语义**：覆盖单条与混长拼批特征掩码一致性、空候选与脏指标安全降级、数值稳定 Softmax/Sigmoid、温度缩放校准拒识、多规则优先级冲突硬裁决、多路异构分数校准与最大余额法（Hamilton）整数坑位守恒分摊。

## 快速运行

```bash
# 1. 运行全量单元测试（纯标准库 unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 运行正常样本全链路演示（输出标准 JSON）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli demo

# 3. 运行脏数据与降级样本演示（验证拒识、硬裁决与空缺安全语义）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli degraded

# 4. 持久化 WAL 策展配额版本更新（带乐观锁 expected-version 校验）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli --db /tmp/museum_rank.db \
  update-quota --expected-version 1 --hall-cap hall_east_01=130 --reason "节假日东厅限流"

# 5. 启动 HTTP 服务（默认端口 8000；Compose 映射宿主 18310:8000）
PYTHONPATH=src python3 -m exhibit_feed_rank.server --host 127.0.0.1 --port 8000
```

## HTTP API 路由

| 方法 | 路径 | 归属模块 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | Core | 健康检查、SQLite WAL 状态与当前生效配额版本号 |
| `GET` | `/routes` | Core | 机器可读路由清单 |
| `GET` | `/api/quota` | M6 | 查询当前策展配额策略、Hamilton 整数坑位分摊、厅位调度参数（九成让位阈值/乘子/相邻开关）与最近台账的终排厅位分布 |
| `GET` | `/api/quota/revisions` | M6 | 查询策略版本历史审计记录 |
| `POST` | `/api/quota/update` | M6 | 乐观锁 CAS 更新展厅限流、题材权重与厅位调度参数（陈旧版本返回 HTTP 409） |
| `POST` | `/api/features/pack` | M1 | 观众/临展特征打包与质量标记 |
| `POST` | `/api/ctr/score` | M2 | 预约点击率精排打分、温度缩放与低置信拒识 |
| `POST` | `/api/crowd/arbitrate` | M3 | 展厅实时客流硬裁决、九成同厅候补降级让位与多规则优先级冲突仲裁 |
| `POST` | `/api/rerank` | M1-M7 | 执行完整精排+题材/厅位双打散+展期重排并落盘 WAL 对账台账（响应含 `hall_distribution`） |
| `GET` | `/api/ledgers` | M7 | 查询近期终排对账台账列表 |
| `GET` | `/api/ledgers/<batch_id>` | M7 | 按批次号检索单条终排台账 |

## 容器部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18310/healthz
```

## 文档索引

- 架构、契约与数据字典：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
