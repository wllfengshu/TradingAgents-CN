# 数据库层归口与 MongoDB → PostgreSQL 迁移计划书

- 状态：**已落地**（2026-12-27 迁移完成：存储层已切到 PostgreSQL，G1 架构门禁 `test/architecture/test_storage_boundary.py` 已启用并清零）
- 起草日期：2026-12-27
- 适用范围：`zstock/` 全部数据读写、`web/backend/` 后端数据访问
- 关联文档：`zstock/data_management/doc/README.md`（数据层职责说明）、`docs/decisions.md`

> 说明：下文第 2 节「现状盘点」（Mongo 集合规模、42 个文件的耦合清单）与第 4~6 节的
> 迁移方案保留为历史决策记录；实际落地形态以 `zstock/data_management/db/` +
> `stores/` + `db/schema/00*.sql` 为准。

---

## 1. 背景与目标

### 1.1 背景

当前项目所有持久化数据都在 MongoDB（现行库名 `tradingagents`）。迁移后 PostgreSQL 的库名定为 **`zstock`**。
库中实际负载是**扁平的宽表 + 复合唯一键**
（行情、资金流、各类预计算因子），只有少量业务集合真正使用嵌套文档（委托台账、影子账快照、策略参数等）。

同时，代码里的数据库访问是分散的：`zstock/data_management/doc/README.md` 早先约定
「数据层是对外唯一入口，不直接连数据库、不各自写查询逻辑」，但现实是 42 个文件直接调用 Mongo API，
其中 38 处通过 `get_database()` 绕过统一查询服务取库句柄，连连接代码也放在 `zstock/common/utils/db_utils.py` 里。

本次迁移分两件事、一步到位：

1. **归口**：所有数据库操作收拢到 `zstock/data_management/` 层，层外只允许调用仓储接口，不允许出现任何驱动代码。
2. **换库**：同一次改造里把存储从 MongoDB 换成 PostgreSQL，上层不感知。

### 1.2 目标（可验证）

| 编号 | 目标 | 验收方式 |
|---|---|---|
| G1 | 除 `zstock/data_management/` 外，全仓库无 `pymongo` / `motor` / `bson` / `psycopg` 的 import | 架构测试 `test/architecture/test_storage_boundary.py` 通过，基线清单清零（✅ 已清零，门禁已启用） |
| G2 | 策略、回测、因子算法的业务规则零改动 | 同参数、同区间的回测净值曲线与迁移前逐位一致（快照对比） |
| G3 | 全量数据无损迁移 | 逐表行数 + 关键列 checksum 一致；交易类表逐 key 相等 |
| G4 | 读写接口对外签名不变 | `DataQueryService` 现有公开方法签名与返回结构不变，既有单测全绿（数据库 fake 层按第 5 节替换） |
| G5 | 唯一约束与原子语义不弱于现状 | 并发下单幂等测试、任务状态机并发测试通过（见 4.3） |
| G6 | 性能不劣化 | 回测取数（`get_ohlcv_batch` 等）耗时 ≤ 迁移前的 1.2 倍；盘后同步总耗时 ≤ 迁移前 |

### 1.3 非目标

- 不改策略规则、因子公式、回测口径、选股逻辑。
- 不趁机重构前端（除数据浏览页外）。
- 不引入 ORM、不做多租户、不做读写分离/分库分表。
- 不保留对 MongoDB 的长期双写（仅过渡期只读对照，见第 6 节）。

---

## 2. 现状盘点（2026-12-27 只读统计）

### 2.1 数据规模

Mongo 现行库 `tradingagents` 共 59 个集合。**zstock 业务实际使用约 20 个集合，约 4700 万文档、逻辑数据量约 22 GB**。

| 集合 | 文档数 | 数据量 | 字段形态 |
|---|---:|---:|---|
| `zstock_ohlcv`（行情） | 20,141,350 | 4.7 GB | 18 个字段，全扁平 |
| `zstock_capital_flow`（资金流） | 9,391,848 | 6.2 GB | 36 个字段，全扁平 |
| `zstock_factor_dragon`（龙头因子） | 8,454,418 | 6.0 GB | 24 个字段，全扁平 |
| `zstock_factor_force`（合力因子） | 8,227,001 | 5.2 GB | 21 个字段，全扁平 |
| `zstock_fundamental_holder`（股东户数） | 434,360 | 55 MB | 扁平 |
| `zstock_fundamental_pershare`（每股指标） | 228,107 | 41 MB | 扁平 |
| `zstock_factor_sector`（板块因子） | 221,783 | 117 MB | 扁平 |
| `zstock_sector`（板块定义） | 6,924 | 13 MB | 内嵌 `stocks[]` 数组 |
| `zstock_stock_info`（股票元数据） | 5,604 | 0.6 MB | 扁平 |
| `zstock_factor_market`（市场因子） | 1,693 | 0.2 MB | 扁平 |
| `zstock_lhb`（龙虎榜） | 1,649 | 0.4 MB | 内嵌 `reasons[]` |
| `zstock_jobs`（任务） | 105 | 1.1 MB | `params` 字段不定形 |
| `zstock_orders`（委托单） | 16 | < 0.1 MB | 内嵌 `commissions[]` / `fills[]` |
| `zstock_strategies` / `zstock_backtests` | 1 / 7 | < 0.1 MB | `params` / `metrics`+`equity` 整块 JSON |
| `zstock_shadow_snapshots` / `zstock_shadow_receipts` | 11 / 7 | < 0.1 MB | 整份快照/回执，`holdings[]` 数组 |
| `zstock_factor_evals` | 0 | — | 扁平 |
| `daily_reconciliation`（对账） | 7 | < 0.1 MB | 整块文档 |

另有历史遗留集合约 6 GB（`stock_daily_quotes` 1722 万 / 5.8 GB、`stock_news` 8.4 万、`stock_basic_info` 1.3 万 等），
仅审计脚本提及名字，业务代码已不读；**迁移不携带**，归档保留在旧库即可。

### 2.2 代码耦合面

- `zstock/` + `web/` 共 162 个 Python 文件，其中 **42 个文件、341 行**直接出现 Mongo 驱动/API 调用。
- `get_database()` 直接取库 **38 处**（绕过 `DataQueryService`）。
- Mongo 特色用法盘点：无事务、无 `$lookup`、无 TTL 索引、无变更流、无 GridFS。
  查询操作符仅 `$gte/$lte/$lt/$gt/$in/$nin/$ne/$or/$and/$exists/$regex`（约 130 处）；
  更新操作符仅 `$set`（36）、`$setOnInsert`（2）、`$unset`（1）、`$push`（1）；
  聚合仅 7 处 `$group`（都在审计/去重脚本里）。
- 真正依赖「文档模型」的点只有 5 处：`zstock_orders.commissions[]/fills[]`、
  `zstock_sector.stocks[]`、`zstock_lhb.reasons[]`、`zstock_strategies.params`、
  `zstock_backtests.metrics/equity`、`zstock_shadow_*` 整份快照、`zstock_jobs.params`。

耦合最多的文件（按命中行数）：

| 文件 | 命中行 | 总行数 | 说明 |
|---|---:|---:|---|
| `zstock/data_management/query_service.py` | 41 | 1676 | 读层主体 + 索引定义（`ensure_indexes`） |
| `web/backend/job_persist.py` | 40 | 408 | 任务状态机、`find_one_and_update` |
| `zstock/order_management/broker.py` | 27 | 1587 | 委托占位、台账追加、成交回报 |
| `zstock/data_management/shadow_store.py` | 24 | 173 | 影子账同步存储（pymongo 同步客户端） |
| `zstock/data_management/script/audit_db_completeness.py` | 19 | 658 | 聚合体检 |
| `zstock/data_management/strategy_store.py` | 17 | 258 | 策略/回测记录 |
| `zstock/common/utils/db_utils.py` | 15 | 222 | 连接管理（motor 异步 + pymongo 同步双栈、隔离会话） |
| `web/backend/daily_reconciliation.py` | 14 | 232 | 对账 |
| `web/backend/routers/mongo_browser.py` | 14 | 219 | 任意集合浏览接口 |
| 其余 33 个文件 | ≤ 9 每文件 | — | 同步脚本、因子脚本、路由、任务脚本等 |

同步/异步现状：`db_utils.py` 维护 motor（异步）与 pymongo（同步）两套客户端；
`isolated_mongo_session`（隔离事件循环的独立连接会话，经 `ContextVar` 注入）用于 Web 后端线程池里起
`asyncio.run` 的任务；`shadow_store.py` 走同步 pymongo，理由是调用方多为同步函数。

测试侧：`test/` 下 **65 个**文件引用 Mongo 或 fake，其中 **34 个**用手写的内存 `FakeDB`/`FakeCollection`
模拟游标与更新操作符语义（如 `test/shadow_store_fake.py`）。

### 2.3 现状与文档约定的差距

| 约定（data_management/doc/README.md） | 现实 | 差距 |
|---|---|---|
| 数据层是唯一读写入口 | 38 处直接 `get_database()`；Web 路由直接拿 `db` 句柄 | 边界失守 |
| 连接由本层全局维护 | 连接代码在 `common/utils/db_utils.py` | 归属错位 |
| 统一查询服务对外 | 多处内联 Mongo 过滤器、`$set` 更新 | 存储细节泄漏 |
| 时间字段统一 UTC | 各域不统一（如影子账用本地时间 `shanghai_now_iso`，策略/回测按 UTC） | 口径待统一（见 4.4） |

---

## 3. 目标架构

### 3.1 分层与依赖规则

```text
+---------------------------------------------------------------+
|  web 后端 | 因子管理 | 策略管理 | 委托执行 | 监控体检与脚本        |  <- 调用方：只依赖 stores / query_service
+---------------------------------------------------------------+
                              |
                              v   (只允许向下依赖，不允许反向 import、不允许直连驱动)
+---------------------------------------------------------------+
| data_management                                               |
|   query_service.py  读接口门面（对外签名不变，内部委托 stores）      |
|   stores/           域仓储：接口与存储无关，不含任何 SQL/驱动细节    |
|   db/               连接池(sync+async)/会话事务/错误翻译/批量写/DDL |
+---------------------------------------------------------------+
        |                                       |
        v                                       v
   PostgreSQL（目标·唯一真源）            MongoDB（过渡期·只读对照，切换后删除）
```

三条硬规则：

1. **R1 驱动封闭**：`pymongo` / `motor` / `bson` / `psycopg` 的 import 只允许出现在 `zstock/data_management/` 内。
2. **R2 接口无存储词汇**：仓储方法签名不得出现 collection 名（集合名）、Mongo 过滤字典、`$in` 等操作符、
   `ObjectId`、`_id`；入出参只用 dict / `DataFrame` / 领域对象 / 基础类型。
3. **R3 门面兼容**：`DataQueryService`（统一查询服务）所有公开方法签名与返回结构与迁移前一致；
   策略层、研究层的调用代码不改。

### 3.2 目录结构（`data_management/` 内新增/调整）

```text
zstock/data_management/
  __init__.py
  query_service.py          # 保留：读门面；内部改为调用 stores（输出现有 DataFrame/dict 形态）
  stores/                   # 新增：域仓储（每个文件 = 一个域，接口 + PG 实现）
    __init__.py
    market_store.py         # 行情、股票元数据、资金流、龙虎榜、基础面、板块（读 + 同步写）
    factor_store.py         # 四类因子集合的读与写（按日覆盖、区间查询）
    order_store.py          # 委托单与台账：占位、状态推进、commissions/fills 追加
    shadow_store.py         # 原 shadow_store.py 升级：影子账快照与调仓回执
    recon_store.py          # 每日对账、实盘对账
    strategy_store.py       # 原 strategy_store.py 升级：策略与回测记录
    backtest_store.py       # 回测记录读写（从 strategy_store 拆出，或并入之，M1 定）
    job_store.py            # 任务（zstock_jobs）与因子评估记录（zstock_factor_evals）
    system_store.py         # 系统元数据：连通性探测、表/列清单（供浏览页与状态接口）
    errors.py               # 域错误：DuplicateRecordError、RecordNotFound 等（或放 db/errors.py）
  db/                       # 新增：存储基础设施（唯一允许出现驱动/SQL 的地方）
    __init__.py
    config.py               # 读 .env：PG_HOST/PG_PORT/PG_DATABASE/PG_USER/PG_PASSWORD/PG_POOL_* 等
    connection.py           # async 池 + sync 池；隔离会话上下文（替代 isolated_mongo_session 语义）
    session.py              # 工作单元/事务上下文：async with db.transaction() -> yields 连接
    errors.py               # 驱动异常 -> 域错误（唯一冲突→DuplicateRecordError 等）
    bulk.py                 # 批量写入：COPY 到 staging + ON CONFLICT DO UPDATE；按主键 upsert 摘要
    schema/
      001_init.sql          # 建表、约束、索引（幂等脚本）
      migrate_runner.py     # 极简执行器：按版本号顺序执行未应用的 SQL 文件
  script/                   # 既有脚本保留；新增 migrate_mongo_to_pg.py、verify_mongo_pg_parity.py
  doc/README.md             # 更新：把 3.1 的规则写进去，追加“归口后的模块地图”
```

公共层调整：`zstock/common/utils/db_utils.py` 删除（或仅留一个弃用转发并在 M6 移除）；
其中 `_load_project_env`（读 .env 填环境变量）移到 `zstock/common/utils/env.py` 或 `db/config.py` 内部；
`get_database` / `isolated_mongo_session` / `_mongo_settings` 等符号迁入 `data_management/db/connection.py`。

`web/backend/` 的归属：路由与任务脚本不新建自己的 store，全部改为依赖上述 `stores/`；
`web/backend/deps.py` 的 `get_db` 依赖删除，改为按需注入 store 或直接调用（store 内部自己取连接）。

### 3.3 域仓储职责与来源对照

| 域 | 目标仓储（module） | 现在散落在哪些文件 | 主要接口职责（示例，非穷举） |
|---|---|---|---|
| 行情/基础面读 | `stores/market_store.py`（经 `query_service` 门面暴露） | `query_service.py`、`web/backend/stock_names.py`、`strategy_section/universe.py`、`routers/data.py`、`routers/workbench.py` | 单只/批量行情、交易日代码集合、资金流近 N 日、龙虎榜、板块及成分、基本面 as-of |
| 因子读 | `stores/factor_store.py`（经门面） | `query_service.py` 因子段、`factor_management/factors_sector.py`、`precompute_factors.py` | 按日/按区间取市场/板块/龙头/合力因子面板 |
| 行情/因子写 | `market_store` / `factor_store` 的写方法 | `script/sync_ohlcv.py`、`sync_capital_flow.py`、`sync_lhb.py`、`sync_sector.py`、`nightly_pipeline.py`、`precompute_factors.py`、`backfill_f41_crowding.py`、`build_conditional_universe_and_eval.py` | 批量按主键 upsert、按日覆盖（原子删+插）、板块快照同步、索引/约束由 DDL 管理 |
| 体检/去重（工具） | `script/audit_db_completeness.py`、`script/dedupe_fundamental_pershare.py` 直接用 `db/` | 同左（本层内部，允许） | 聚合统计、重复检测、唯一约束加固 |
| 委托 | `stores/order_store.py` | `order_management/broker.py`、`order_management/orders.py`、`web/backend/order_reconciliation.py`、`routers/orders.py`、`shadow_rebalance.py`、`signal_service.py`、`job_scripts/*`（含 `_base.py`、`morning_0927`、`intraday_0930`、`postmarket_1800`、`morning_deferred_buys`） | 原子占位（唯一约束）、状态推进、commissions/fills 追加、按 order_id/xt_order_id 查询、对账更新 |
| 影子/对账 | `stores/shadow_store.py`、`stores/recon_store.py` | `data_management/shadow_store.py`、`web/backend/daily_reconciliation.py`、`performance.py`、`routers/shadow.py`、`routers/reconciliation.py`、`routers/performance.py` | 快照/回执按日 upsert 与前后取数、对账日记录读写、净值重建所需成交与行情 |
| 策略/回测 | `stores/strategy_store.py`、`stores/backtest_store.py` | `data_management/strategy_store.py`、`routers/strategies.py`、`routers/backtests.py` | 策略 CRUD、回测记录创建/结束写回/摘要列表/详情 |
| 任务/系统 | `stores/job_store.py`、`stores/system_store.py` | `web/backend/job_persist.py`、`routers/jobs.py`、`routers/factors.py`、`workbench.py`、`routers/monitor.py`、`routers/sources.py`、`main.py` 启动钩子、`deps.py`、`routers/mongo_browser.py` | 任务创建/更新/查询/回收、原子状态转换、因子评估记录、连通性/元数据清单 |
| 数据浏览 | `stores/system_store.py` + `routers/db_browser.py`（由 `mongo_browser.py` 改造） | `routers/mongo_browser.py`、前端 `DataBrowsePage.tsx`、`api.ts` | 列出可浏览表、列元信息（`information_schema`）、只读分页查询 |

注：`zstock/data_management/shadow_store.py` 与 `strategy_store.py` 从“模块文件”升级为“stores/ 下的仓储实现”，
旧路径如需要可在过渡期留 `from zstock.data_management.stores.shadow_store import *` 兼容层，M6 删除。

### 3.4 接口约定

**同步/异步形态**：仓储同时提供 async 接口（主形态，Web/异步脚本用）与 sync 接口（给线程池/同步脚本用）；
两者共享同一套 SQL 与同一份错误定义，底层分别使用 async 池与 sync 池（详见 4.2）。
接口签名一律关键字参数、只收基础类型与 dict（返回 `DataFrame` 仅允许出现在 `query_service` 门面内部）。

示例（`stores/shadow_store.py`）：

```python
async def save_snapshot(payload: dict) -> None: ...            # 按 trade_date（交易日）upsert 快照
async def load_snapshot(trade_date: str) -> dict | None: ...
async def list_snapshots() -> list[dict]: ...                  # 按 trade_date 升序
async def latest_snapshot(before: str | None = None) -> dict | None: ...
async def save_receipt(payload: dict) -> None: ...
async def load_receipt(snapshot_date: str) -> dict | None: ...
# 同步形态同名加 _sync 后缀，或同名函数由调用方经 db.session.sync_guard() 调用，M1 试点时二选一定稿
```

示例（`stores/order_store.py`）：

```python
async def claim_order(order_id: str, document: dict) -> None:
    """凭 order_id 唯一约束原子占位；已存在时抛 DuplicateRecordError（由 broker 捕获判定为幂等重放）。"""

async def update_order(order_id: str, fields: dict) -> int: ...
async def append_commission(order_id: str, entry: dict) -> None: ...   # 原“读-改-写整个 commissions 数组”收进事务内
async def find_by_xt_order_id(xt_order_id: str) -> dict | None: ...    # 原按 commissions.xt_order_id 内嵌路径查
async def list_orders(status: str | None = None, limit: int | None = None) -> list[dict]: ...
```

**错误体系**（`data_management/db/errors.py`）：

| 域错误 | 含义 | 旧实现对应 |
|---|---|---|
| `DuplicateRecordError` | 唯一约束冲突 | `pymongo.errors.DuplicateKeyError`（broker 目前捕获它做幂等判定，改捕获域错误） |
| `RecordNotFoundError` | 要求存在却查不到 | `.find_one_and_update` 返回 None 的场景 |
| `StorageUnavailableError` | 连接失败/超时 | 驱动连接异常（Web 层目前转 503，保持） |
| `DataIntegrityError` | 违反 CHECK/NOT NULL | Mongo 无对应概念（新增能力，只做兜底） |

**命名与返回约定**：

- 金额/比率/量统一 `float`（PG `double precision`）；缺失一律 `None`（PG `NULL`），接口禁止返回 `NaN`。
- 日期入参沿用现状兼容 `YYYY-MM-DD` 与 `YYYYMMDD`，在仓储入口用 `normalize_date` 归一后存 `date`。
- 市场代码统一 6 位字符串入参出参（沿用 `normalize_code`），PG 用 `char(6)`/`text` 均可，接口保持 str。
- 时间戳：`timestamptz`；对外出参统一带时区信息的 ISO 字符串（修掉历史上“无时区字符串被前端当本地时间”的坑，见数据层文档第八节）。

### 3.5 PostgreSQL 表设计草案

命名：表名沿用集合名去掉 `zstock_` 前缀（`ohlcv`、`capital_flow`、`factor_dragon`…），视图以外不建 `zstock_` 前缀；
`daily_reconciliation` 等非前缀集合原名照用。以下为初稿，最终版写进 `db/schema/001_init.sql`。

| 表 | 来源集合 | 行量级 | 主键 / 唯一约束 | 备注 |
|---|---|---:|---|---|
| `ohlcv` | `zstock_ohlcv` | 2014 万 | PK `(code, trade_date, period)` | `PARTITION BY RANGE (trade_date)`，按月分区；索引 `(code, period, trade_date)`、`(period, trade_date)`；`period ∈ {D,W,M,5m,1m}` 用 `text + CHECK` |
| `capital_flow` | `zstock_capital_flow` | 939 万 | PK `(code, trade_date, period)` | 可按 `trade_date` 月分区；索引 `(code, period, trade_date)`、`(trade_date, period)` |
| `factor_market` | `zstock_factor_market` | 1.7 千 | PK `(trade_date)` | 列：`index_code, index_name, ma_window, trend_gap` |
| `factor_sector` | `zstock_factor_sector` | 22 万 | 唯一 `(trade_date, sector_code)` | 加索引 `(sector_code, trade_date)` |
| `factor_dragon` | `zstock_factor_dragon` | 845 万 | 代理键 `id bigserial`；`(trade_date, sector_code, code)` 建索引 | 现索引非唯一（同股同属多板块）；迁移前先探测该组合是否存在重复，有则保持非唯一索引 |
| `factor_force` | `zstock_factor_force` | 823 万 | 唯一 `(trade_date, code)` | 加索引 `(code, trade_date)` |
| `stock_info` | `zstock_stock_info` | 5.6 千 | PK `(code)` | 索引 `(is_mainboard, is_st)` |
| `sector` | `zstock_sector` | 6.9 千 | PK `(sector_code, source)` | `stocks` 拆出到 `sector_members`（见 D4） |
| `sector_members` | 由上表 `stocks[]` 展开 | 约等于成分对总数 | PK `(sector_code, source, code)` | 若选 JSONB 方案则本表不存在 |
| `lhb` | `zstock_lhb` | 1.6 千 | PK `(code, trade_date)` | `reasons` 用 `jsonb`；索引 `(trade_date DESC)` |
| `fundamental_pershare` | `zstock_fundamental_pershare` | 22.8 万 | 唯一 `(code, ann_date)` | 迁移前探测重复（历史上出过重复） |
| `fundamental_holder` | `zstock_fundamental_holder` | 43.4 万 | 代理键 `id bigserial` + 索引 `(code, ann_date)`、`(code, end_date)` | 现有索引均非唯一，主键待定（探测重复后定） |
| `orders` | `zstock_orders` | 16 | PK `(order_id)` | `commissions jsonb`、`fills jsonb`（原样存）；索引 `(status)`；要按 `xt_order_id` 查，加生成列或表达式索引（见 D3） |
| `shadow_snapshots` | `zstock_shadow_snapshots` | 11 | PK `(trade_date)` | 整份快照 `payload jsonb` + 冗余顶层列（`trade_date`、`signal_trade_date`、`market_grade`、`book_state`、`regime`、`volatility_regime`、`holdings jsonb`） |
| `shadow_receipts` | `zstock_shadow_receipts` | 7 | PK `(snapshot_date)` | `payload jsonb` |
| `strategies` | `zstock_strategies` | 1 | PK `(id)` | `params jsonb`；索引 `(name)`、`(updated_at DESC)` |
| `backtests` | `zstock_backtests` | 7 | PK `(id)` | `metrics jsonb`、`equity jsonb`；索引 `(strategy_id, created_at DESC)` |
| `jobs` | `zstock_jobs` | 105 | PK `(id)` | `params jsonb`；索引 `(status)`、`(created_at DESC)`、`(kind, params->>'trigger', created_at DESC)` |
| `factor_evals` | `zstock_factor_evals` | 0 | `id bigserial` | 索引 `(created_at DESC)`、`(job_id)`、`(layer, field, created_at DESC)` |
| `daily_reconciliation` | `daily_reconciliation` | 7 | 主键待侦察（探测实际字段后定） | 先按 `payload jsonb` + 日期键，M4 细化 |

`factor_dragon` 使用代理键意味着 upsert 不能靠自然键 `ON CONFLICT`，`precompute_factors` 的写路径为「按日删 + 批插」，天然兼容；
若后续需要幂等重放，再加 `(trade_date, sector_code, code)` 唯一约束（同样先探测重复）。

索引与约束的 DDL 全部集中在 `data_management/db/schema/`，取代现 `ensure_indexes()`（幂等建索引逻辑）；
`main.py` 启动时改为“runner 检查 schema 版本”，不再在应用内拼 `IndexModel`。

### 3.6 目标环境现状（2026-12-27 实测）

- 实例：本机 `127.0.0.1:5432`，PostgreSQL **18.7**，用户 `postgres`（superuser），库 **`zstock`**（UTF8 / C.UTF-8 / timezone `Asia/Shanghai` / `max_connections=100`），**当前为空库**（仅 `plpgsql`，0 张表）。
- 驱动：`.venv` 已安装 `psycopg[binary] 3.3.11` + `psycopg_pool 3.3.4`，Python 3.14 可用（原 R10 关闭）。
- 冒烟结论：前段建临时表/写入 `jsonb`+`date`+`timestamptz`、唯一冲突（`psycopg.errors.UniqueViolation`，SQLSTATE 23505，可取 `diag.constraint_name`）、`public` schema 建表删表权限均正常。
- 尚未做：`.env` 未写入 `PG_*` 连接项；`db/` 骨架与 `001_init.sql` 未落地（属 M0）。

---

## 4. 关键设计决策

每条给出推荐与理由；标 **[待拍板]** 的需在 M0 评审时确认（汇总见第 8 节）。

### 4.1 驱动与连接 **[待拍板]**

- **库名与连接参数**：目标库名 **`zstock`**（已确认，2026-12-27），连接串形如 `postgresql://<user>:<pass>@<host>:<port>/zstock`；
  配置读 `.env` 的 `PG_HOST/PG_PORT/PG_DATABASE/PG_USER/PG_PASSWORD/PG_POOL_*`，其中 `PG_DATABASE` 默认值即 `zstock`
  （对齐现有 `MONGODB_DATABASE` 默认值写死在代码里的做法，`.env` 不配也能起）。
  现行 Mongo 库名 `tradingagents` 保持不变，只作为过渡期只读源与对账基准，切换完成后不再被文件/配置引用。
- **推荐**：`psycopg` 3.x（binary 发行 + `psycopg_pool`），**不引 ORM、不引 SQLAlchemy**。
  理由：同步/异步同一套 SQL 与同一套连接 API（async 用 `AsyncConnection`/`AsyncConnectionPool`，sync 用 `Connection`/`ConnectionPool`），
  恰好对上项目现状的同步/异步混合调用；`COPY` 支持好，适合千万行导入；依赖少。
  风险：Python 3.14 环境需在 M0 首项任务验证 psycopg 二进制包安装可用（不可用则退回源码编译或选型复核）。
- 备选：`asyncpg`（仅异步、性能更高）+ `psycopg`（仅同步脚本）双驱动 —— 不推荐，两套 SQL 参数风格、两处错误映射，维护成本翻倍。
- DDL 管理：纯 SQL 文件 + 约 100 行的 `migrate_runner.py`（记录已应用版本于 `schema_migrations` 表）；
  不引 Alembic（迁移频度低、单人维护，Alembic 带来的模型声明与现有“SQL 直写”风格不匹配）。若团队更习惯 Alembic 可换，成本约 +0.5 人日。

### 4.2 同步/异步双形态 **[待拍板]**

现状：同一份脚本既是独立 CLI（同步入口）又被 Web 后端线程池调用（隔离事件循环）。换 PG 后：

- 进程内维护 **async 池**（给事件循环内的调用：FastAPI 主循环、异步同步脚本）与 **sync 池**（给线程/同步脚本）。
- 线程池里若需跑异步代码（现状 `asyncio.run`），用独立 async 池（等价于现 `isolated_mongo_session` 的语义），
  通过 `ContextVar` 注入当前连接/池覆盖，保证不串用主循环的池。
- 同步调用点（如 `shadow_store` 的 7 个调用方）**优先保留同步签名**，走 sync 池，避免改动它们所在线程模型；
  异步调用点走 async。两套只是同一 SQL 函数的包装。
- **不做**「全项目改全异步」（把同步脚本/线程模型推倒重来），风险与收益不成比例。

### 4.3 事务与并发语义

PG 有事务，但迁移原则是**先保语义、再谈加强**：

| 现状依赖 | PG 对应 | 注意点 |
|---|---|---|
| `order_id` 唯一索引做“先占位再下单”原子抢占，捕获 `DuplicateKeyError` | 同一 `UNIQUE(order_id)` + `INSERT ... ON CONFLICT DO NOTHING` 或捕获 `UniqueViolation` 翻译为 `DuplicateRecordError` | 捕获类型从驱动异常换成域错误；并发测试必须写（多协程抢同一 order_id，只允许 1 个成功） |
| `find_one_and_update` 做任务状态机原子转换（`job_persist.py`） | `UPDATE ... WHERE id=$1 AND status=$2 RETURNING *`，影响行数为 0 即竞争失败 | 必须保留“以旧状态为条件”的 CAS 语义，不能改成读-改-写 |
| 影子账/策略 `replace_one(..., upsert=True)` | `INSERT ... ON CONFLICT (pk) DO UPDATE` | 快照用 `payload jsonb` 整份覆盖，天然等价 |
| 委托台账“读整个 `commissions` 数组→改→整体写回” | 事务内 `SELECT ... FOR UPDATE` 再改 `jsonb` 写回 | 或迁为子表（见 D3）；先按 JSONB 等价实现，把并发写冲突风险显式化 |
| `delete_many(按日) + insert_many`（因子预计算，非原子） | 单事务内 `DELETE` + `INSERT`（COPY） | 语义从“可能半删”变“原子可见”，是加强，需在对照测试里确认无调用方依赖中间态 |
| `bulk_write(ordered=False)` 部分失败续跑 | 分批（如每 5000 行）事务，失败批次记录后继续其余批次，最后统一抛 | 保留现有“部分失败要显式失败告警”的业务语义（数据层文档第三节） |

### 4.4 数据类型口径

- **日期**：入参兼容两格式（`normalize_date`），落库 `date`。迁移前全表扫描，把混存的 `20260701` 型统一成 `date`，冲突进隔离报告。
- **浮点与缺失**：Mongo 里存在显式 `NaN`/`Inf`（如停牌日算出的振幅）。约定：落库时 `NaN → NULL`，接口出参 `None`；
  如对照测试发现某因子逻辑把 NaN 当特征值参与计算（而不是缺失），单独登记例外，不在仓储层偷偷处理。**这是双读对照最易出假阳性的点，需在白名单里逐个确认。**
- **列名不一致**：抽样发现 `zstock_ohlcv` 同时存在 camelCase 字段（`preClose`、`suspendFlag`）与 snake_case 字段（`pre_close`、`turnover_rate`）；接口当前实际返回哪套需以调用方为准。归口时在 `market_store` 入口定死输出键集（推荐统一 snake_case），并用快照测试锁定。
- **时间戳**：`timestamptz`，出参 ISO 8601 带偏移；策略/回测沿用 UTC（文档既有约定），其记录仍按 UTC 存；影子账若保留本地时间口径，在 `shadow_store` 内部统一转换后再入出，不让两套口径混到调用方。
- **`_id`**：Mongo 用业务键当 `_id` 的地方（影子账以 `trade_date` 为 `_id`、回执以 `snapshot_date` 为 `_id`）改为对应自然主键列，查询里的 `sort("_id", -1)` 全部显式改为按该列排序。`ObjectId` 仅出现在 `zstock_jobs` 等由数据库自动生成的 `_id` 上，改为 `uuid` 或 `bigserial`（M4 按表定）。

### 4.5 批量写入与迁移管道

- 热路径（每天同步的当日数据，几十万行级）：`psycopg` 的 `executemany`（管道模式）+ `INSERT ... ON CONFLICT DO UPDATE`，按批提交。
- 历史回灌/迁移（千万行级）：`COPY ... FROM STDIN (FORMAT csv)` 进 `UNLOGGED` staging 表，再 `INSERT ... SELECT ... ON CONFLICT DO UPDATE` 合并；全程分区表按日期段逐段灌。
- 迁移脚本 `script/migrate_mongo_to_pg.py`：按表声明式配置（源集合→目标表、字段映射、类型转换、键列、批大小），
  从 MongoDB 分页读取（按 `_id`/日期游标，避免大 skip）→ 清洗 → COPY；支持 `--table`/`--dry-run`/`--resume`（记录断点）。
- 对账脚本 `script/verify_mongo_pg_parity.py`：逐表输出「行数、主键最小/最大、关键数值列 SUM/COUNT(NULL)、抽样 200 行逐字段 diff」；
  大表抽样比对 + 全量 checksum（对关键列 `md5(sum(...))` 类聚合两边各算一遍，避免逐行拉取 20M 行）。

### 4.6 边界门禁（G1 的落地方式）

已落地：`test/architecture/test_storage_boundary.py`（2026-12-27）。

1. 用 `ast` 遍历仓库内所有 `.py`（跳过 `.venv` / `node_modules` / `.workbuddy` 等目录）的 import，
   含 `__import__` / `importlib.import_module` 的常量字符串参数。
2. 不维护 allowlist：历史 42 个文件的耦合基线已随迁移清零，测试改为硬约束——
   旧 Mongo 驱动（`pymongo` / `motor` / `bson` / `gridfs`）任何位置都不允许再出现；
   PostgreSQL 驱动（`psycopg` / `psycopg_pool` 等）仅允许出现在 `zstock/data_management/` 内
   （含其 `script/` 子目录）。命中即失败，并列出违规文件与模块。
3. 另带两条自检：扫描器能识别 `import` / `from ... import` / 动态 import；
   `zstock/data_management/db/connection.py` 确实在使用 PG 驱动（防止门禁空转）。
4. 相关清理：`test/zstock/data_management/test/conftest.py` 中内存模拟 Mongo 驱动的
   `_match` / `FakeCursor` / `FakeCollection` / `FakeMongoDB` / `FakeDatabaseService`
   （含 `bson.ObjectId`）已删除；`test/web/test/test_api_small.py` 未使用的 `bson` import 已删除。

---

## 5. 实施计划

### 5.1 路线选择

采用**逐域绞杀**（每个域 = 一条独立竖切，可单独回滚），**不做**“先把 42 个文件全部改写成 Mongo 版仓储、再整体换 PG”的两段式
（那样每套接口写两遍，第一遍纯损耗）。每个域按统一 SOP 走：

1. **定接口**：从调用点反推，只暴露业务语义方法；接口评审（确认签名里没有 collection/过滤字典/`_id` 泄漏）。
2. **建表 + 导该域数据**：SQL DDL 进 `schema/`；该域集合导 PG；跑逐表对账。
3. **写 PG 实现**：`stores/<domain>`；错误翻译；同步/异步形态按 4.2 定稿。
4. **改调用方**：把该域所有直连代码改为调仓储；从 allowlist 划掉；删除该域 Mongo 旧路径。
5. **双读对照**：同一调用走旧 Mongo 路径与新 PG 路径，输出归一化后断言相等（大表用抽样 + checksum，小表全量）；
   快照差异为零才删旧代码。
6. **收尾**：该域测试改为“仓储接口层 fake 或 PG 测试库 fixture”（见 5.3），不再模拟驱动游标。

**灰度/开关**：过渡期每域保留一个进程级开关（环境变量 `STORAGE_BACKEND=mongo|pg|dual`，`dual` 只读时双读比对），
M6 全量切换稳定一周后删除开关与 Mongo 侧代码。

### 5.2 里程碑

| 里程碑 | 内容 | 交付物 | 验收标准 | 人日 |
|---|---|---|---|---:|
| **M0 基础设施与门禁** | `db/` 骨架（config/connection/session/errors/bulk）；PG 依赖安装验证（Python 3.14）；`001_init.sql` 首批核心表；`migrate_runner.py`；架构测试 + allowlist；把 42 文件清单固化 | `db/` 可连通 PG、建表示例运行；边界测试可跑 | `pytest test/architecture` 绿；建表脚本可在空库幂等执行；连接池 sync/async 各一条冒烟 | 3-4 |
| **M1 契约与试点（影子账）** | 定稿错误体系与同步/异步包装方式（`_sync` 后缀 vs sync_guard 二选一）；`shadow_store` 两接口（快照/回执）迁 PG；旧 11+7 份数据导入；对调用方（`shadow_rebalance.py`、`routers/shadow.py`、`performance.py`、`job_scripts`）改依赖 | `stores/shadow_store.py`（PG 版）+ 对账脚本首版 + 更新后的 `data_management/doc/README.md` 契约章节 | 新旧输出逐字段相等（17 份数据全量比对）；相关单测绿；allowlist 划掉 `shadow_store.py` 及调用方中直接命中项 | 3-4 |
| **M2 行情/因子读** | `market_store` / `factor_store` 读方法 + `query_service` 门面改内部委托；大表 DDL 与分区（`ohlcv`、`capital_flow`、四类因子）；全量历史导入 + 对账；`_OHLCV_PROJECTION`（行情输出字段集）键名口径定稿（snake_case） | 门面实现替换 + 导入/对账可重复执行 | 同一回测跑出的净值/持仓/信号与迁移前逐位一致（至少 2 个年度区间 + 1 次全量夜跑）；取数耗时 ≤ 1.2× 基线；allowlist 划掉 `query_service.py`、`stock_names.py`、`universe.py`、`routers/data.py` 等 | 6-8 |
| **M3 同步写与因子写** | `sync_ohlcv / sync_capital_flow / sync_lhb / sync_sector / nightly_pipeline` 改 UPSERT+COPY 管道；`precompute_factors` 按日覆盖改单事务删+插；`backfill_f41_crowding`、`build_conditional_universe_and_eval`；`dedupe_*`、`audit_*` 改 SQL | 写方法入库 + 改造后的 6 个脚本 + 迁移脚本成熟版 | 任一同步连跑两次行数/内容不变（幂等）；失败批次仍触发整体失败告警（有测试）；连续 3 晚夜跑从 PG 出数，因子面板与按 Mongo 计算的同日结果一致 | 6-8 |
| **M4 业务域（影子→策略→任务→委托）** | 依序：`strategy_store`/`backtest_store`（`routers/strategies`、`routers/backtests`）；`job_store`/`system_store`（`job_persist.py` 状态机、`routers/jobs`、`workbench`、`routers/factors`、`routers/monitor`、`routers/sources`）；`order_store`（`broker.py`、`routers/orders`、`order_reconciliation.py`、`shadow_rebalance.py`、`signal_service.py`、`job_scripts/*`）；`recon_store`（`daily_reconciliation.py`、`performance.py`、`routers/reconciliation`） | 各 store + 改造后调用方 | 委托并发占位幂等测试（同 order_id 多协程仅 1 成功）；任务状态 CAS 并发测试；对账/净值接口输出与旧一致；allowlist 剩余 ≤ 2 文件 | 5-8 |
| **M5 Web 收口** | 删除 `deps.get_db` 注入；`routers/*` 全部改为依赖 store；`mongo_browser.py` 改 `db_browser.py`（`system_store.list_tables/columns` + 只读分页，白名单）；前端 `DataBrowsePage.tsx`、`api.ts` 同步改；`main.py` 启动改 schema 检查；`web` 侧 allowlist 清零 | 全路由无直连；浏览页可用 | `test/architecture` 对 `zstock` 与 `web` 两侧均清零通过；`/api/mongo/*` 下线或改名后前端无残留引用；原有接口契约测试全绿 | 3-5 |
| **M6 切换与清理** | 冻结写入（停调度/停外部触发）→ 终量迁移+对账 → 切 `STORAGE_BACKEND=pg` → 观察一周 → 删 Mongo 分支、`pymongo/motor` 依赖、`db_utils.py` 残留、Mongo 专属测试；数据备份归档 | 切换记录 + 清理后主干 | 一周内无 500/夜跑失败/对账不平；`requirements.txt` 无 `pymongo`/`motor`；`grep` 全仓无 `pymongo`/`motor` | 4-6 |
| **合计** | | | | **30-43** |

中值约 36 人日；两人并行时 M2 与 M4 前段可部分重叠，墙钟约 4-6 周（不含评审等待）。

关键依赖：M1 依赖 M0 的 `db/` 与错误体系；M2、M3 依赖 M1 定稿的接口范式；M4 依赖 M1/M2；M5 依赖 M4 完成（路由所依赖的 store 齐了才迁 `get_db`）；M6 依赖全部。

### 5.3 测试策略

现状 65 个测试文件引用 Mongo/fake、34 个自建 `FakeDB`。归口后测试改两层：

- **仓储层 fake**：在 `stores` 接口层手写内存实现（如 `FakeShadowStore`），测业务逻辑用；不再模拟
  `find/update_one/bulk_write` 游标语义（Mongo 版 `FakeDB` 因此下线或改写）。
- **PG 集成**：建 `test_db` fixture（本机 PG 上每次会话建临时 schema，跑 `001_init.sql`，用例级事务回滚或 truncate）；
  标 `@pytest.mark.pg`，CI 无 PG 时跳过、本机全量跑。集成覆盖：唯一约束/冲突翻译、事务回滚、分区剪枝可行性、COPY 写入、并发占位（`asyncio.gather` 20 个抢同一键）。
- **黄金快照**：M2 前先把“现网数据 + 现网代码”的关键计算输出落成快照（2 个年度区间的回测结果、若干只股票的取数 DataFrame、因子面板摘要、影子账目标仓），PG 侧必须逐位复现；快照留在 `test/fixtures/golden/`。

---

## 6. 切换与回滚

**切换方式（推荐：停写一次性切）**：

1. 选非交易日或盘后窗口（建议周五盘后至周六，停 `nightly_scheduler`（夜跑调度器）与 Web 触发外部入口，确认无在跑任务）。
2. 记检查点：旧库文档数、各表 checksum。
3. `migrate_mongo_to_pg.py` 增量补跑（前一轮全量已就绪的话只跑变更表）。
4. `verify_mongo_pg_parity.py` 全表通过 → 切环境变量 → 启动服务 → 冒烟：登录浏览、夜跑一整轮、盘前体检、回测跑一笔。
5. 观察一周（每日对账、看板核对）；期间 Mongo 只读保留，可回滚（切回环境变量 + 重放期间写入，需手工，所以窗口越短越好）。

**回滚条件**：切换后任一冒烟失败且 30 分钟内定位不到 → 立即切回 Mongo；所以切换前必须演练一遍完整切换脚本。

**不建议**长期双写：两套写入一致性、顺序、冲突处理的复杂度远高于收益；若绝对不能接受停写窗口，退而求其次的替代方案是
“按域读切换 + 读期间旧库禁写”（影子/对账等低频域可先行切换验证），但仍推荐单窗口一次性切。

---

## 7. 风险登记

| # | 风险 | 影响 | 概率 | 应对 |
|---|---|---|---|---|
| R1 | 历史数据违反新约束（重复键、脏日期、空键、类型混杂） | 导入失败/静默丢行 | 高 | M0 先做“数据体检 SQL”（`GROUP BY 键 HAVING count>1`、日期格式普查、NULL 键统计）；不合规行进 `quarantine_*` 表并出报告人工裁决，不自动丢 |
| R2 | `NaN`/`Inf` 语义差异导致双读对照假阳性或真差异被淹 | 对账噪声、漏掉真 bug | 高 | 白名单逐个确认（是否参与计算）；对照工具按字段输出差异类型分布 |
| R3 | 4700 万行导入与建索引耗时超窗口 | 切换拖期 | 中 | 提前在 M2 就完成历史导入（不等 M6）；先 COPY 后建索引；按月分区逐段导入 |
| R4 | 委托原子占位语义被破坏 | 重复下单（资金损失） | 低（改错时高） | 保留唯一约束；错误翻译单测；并发测试进 CI；M4 验收一票否决项 |
| R5 | 事件循环串用（sync/async 池混用、线程池跑 async） | 运行期偶发报错，难复现 | 中 | ContextVar 注入覆盖 + 每域必须有“线程池里跑同步+异步”的集成用例；对照现 `isolated_mongo_session` 注释里的历史事故逐条回归 |
| R6 | 测试大改导致回归盲区 | 隐蔽功能坏 | 高 | 先落黄金快照（5.3），后改测试；每域改动用“对照 diff 为空”做硬门槛 |
| R7 | 前端数据浏览页依赖文档语义，改造后被用户功能回退 | 体验回退 | 中 | 先与用户确认是改表浏览器还是下线（D5）；若改，保留“选中表→条件筛选→分页”主流程 |
| R8 | 时间字段口径不一（UTC vs 本地）在迁移中被“归一”改错值 | 显示/对账偏差 8 小时 | 中 | 逐域核对现有写入口径（doc 已记录过一次 UTC bug），在 store 文档写明每域口径；出参统一 ISO 带时区 |
| R9 | 夜跑/盘前任务与切换窗口冲突 | 某晚数据缺失 | 中 | 切换只安排在非交易日并显式停调度器；切完立即人工触发一次夜跑验证 |
| R10 | Python 3.14 下 psycopg 二进制包/驱动兼容问题 | 基础选型受阻 | 低 | ~~M0 第一天验证~~ **已关闭（2026-12-27）**：`psycopg[binary] 3.3.11` + `psycopg_pool 3.3.4` 在 Python 3.14.7 安装、连接、读写、异常均通过 |

---

## 8. 待拍板决策清单（M0 评审逐条过）

| # | 决策 | 推荐 | 若选非推荐项的影响 | 期限 |
|---|---|---|---|---|
| D1 | 驱动：`psycopg3` 单驱动 vs `asyncpg`+`psycopg` 双驱动；DDL 用纯 SQL + 小 runner 还是 Alembic | `psycopg3` + 纯 SQL runner | 双驱动多维护一套错误/参数风格；Alembic 多 0.5 人日与一套模型声明 | M0 前 |
| D2 | 同步/异步：保留双池（同步调用方走 sync 池） vs 全项目异步化 | 保留双池 | 全异步要重排线程池与 `asyncio.run` 结构，工作量 +30% 以上且风险大 | M0 前 |
| D3 | 委托的 `commissions[]/fills[]`：JSONB 原样存 vs 拆子表 | JSONB 原样存（`commissions.xt_order_id` 查询用表达式索引或生成列） | 拆子表要重写台账读改写逻辑与前端取数形态，M4 委托域 +3-4 人日 | M4 前 |
| D4 | 板块成分 `stocks[]`：拆 `sector_members` 表 vs JSONB 数组 | 拆表（量小、可 JOIN；`factors_sector` 的转置逻辑几乎不用动） | JSONB 少建一张表但不便后续关联查询 | M2 前 |
| D5 | 数据浏览页（`mongo_browser` + `DataBrowsePage.tsx`）：改表浏览器 vs 下线 | 改表浏览器（只读、白名单） | 下线省 1-1.5 人日但丢失排障工具 | M5 前 |
| D6 | 切换窗口：可接受半天停写一次性切 vs 要求零停写双写/分域切 | 半天停写 | 双写方案一致性复杂度高，工期 +5 人日以上且长期维护负担 | M6 前 |
| D7 | 目标库形态与版本：本机/容器/云托管；PG 大版本；是否趁迁移上分区 | 本地或容器 PG（版本以 M0 环境确认为准，建议 16+）；`ohlcv`、`capital_flow` 按月分区 | 云托管需网络/账号另行准备；不分区则大表清理与查询剪枝收益让渡 | M0 前 |

**已定事项（无需再议）**：目标库名 **`zstock`**（2026-12-27 确认）；表名不带 `zstock_` 前缀（见 3.5）；目标实例为本机 PostgreSQL 18.7 的 `zstock` 空库（见 3.6）。

---

## 9. 附录

### 9.1 附录 A：现状代码耦合清单（allowlist 初稿，按命中行数降序）

见 2.2 表格前 9 项 + 其余 33 个文件（`script/sync_*`、`factor_management/script/*`、`strategy_management/script/*`、
`data_management/strategy_store.py`、`web/backend/*` 若干），完整清单原计划以
`test/architecture/test_storage_boundary.py` 生成时固化。
（**已落地**：2026-12-27 迁移完成后该清单已全部清零，门禁测试不再需要 allowlist，改为直接断言零违规。）

### 9.2 附录 B：MongoDB 集合规模快照（2026-12-27，`collStats`）

见 2.1 表。总文档数约 4700 万（zstock 使用中集合），总逻辑大小约 22 GB；
`zstock_ohlcv`、`zstock_capital_flow`、`zstock_factor_dragon`、`zstock_factor_force` 四张表占 97% 以上数据量，是迁移时间的主要来源。
旧库另存历史集合约 6 GB（不在迁移范围）。

### 9.3 附录 C：术语

| 术语 | 含义 |
|---|---|
| 归口 | 把散落各处的数据库访问全部收拢到 `data_management` 层，层外不再出现驱动代码 |
| 仓储（store） | 面向某个业务域、封装该域全部持久化操作的对象；接口用业务语汇，不暴露存储细节 |
| 门面（facade） | `DataQueryService`，对上层保持既有读方法签名，内部转调仓储 |
| 绞杀者式迁移 | 按域逐块替换旧实现、每块可独立验证和回滚，而非一次性整体替换 |
| 双读对照 | 同一调用同时走新旧两条路径并断言输出一致，是删除旧代码的前置门槛 |
| 域错误 | 驱动无关的业务异常类型（如 `DuplicateRecordError`），由 `db/errors.py` 从驱动异常翻译而来 |
