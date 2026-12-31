# zstock 数据管理模块 (Data Management)

数据层是 zstock 唯一直接读写 PostgreSQL（库名 `zstock`）的地方，负责数据的存取、同步、
完整性检查，不做选股、打分这类业务判断。研究层、策略层、执行层、Web 后端都通过本层
提供的入口读写数据库，不自己连库、不自己拼 SQL。

```text
第 0 层：治理与监控层
第 1 层：数据层（data_management）  ← 本文档
第 2 层：研究层（factor_management）
第 3 层：策略层（strategy_management）
第 4 层：执行层（order_management）
```

---

## 一、分层总览

数据层内部再分四层，上层只能调下层，不能越级：

```text
调用方：Web 后端路由 / job 脚本 / 研究·策略脚本 / 夜跑调度
   │
   ├─ 门面层      query_service.DataQueryService（查询单例门面）
   │              shadow_store.py / strategy_store.py（带兜底的兼容薄层）
   ├─ 仓储层      stores/*_store.py（每个业务域一个模块：纯 SQL + 行转换）
   ├─ 基础设施层  db/（配置、连接池、事务、批量写入、错误翻译、schema 迁移）
   └─ 存储        PostgreSQL 18（库 zstock，表结构见 db/schema/*.sql）

旁路：script/ 脚本层（同步/夜跑/审计等编排入口，内部同样只走上面三层）
```

| 层 | 位置 | 一句话定义 |
| --- | --- | --- |
| 基础设施层 | `db/` | 管"怎么连、怎么写、出错怎么翻、表怎么建"，不含任何业务表知识 |
| 仓储层 | `stores/` | 一个业务域一个模块，是 SQL 的实现本体，入参出参都是普通 dict |
| 门面层 | `query_service.py`、`shadow_store.py`、`strategy_store.py` | 对调用方暴露稳定接口与口径，做参数归一、结果兜底 |
| 脚本层 | `script/` | 同步外部数据、跑每晚流水线、完整性审计、历史去重 |
| 生命周期入口 | `common/utils/db_utils.py` | 给脚本和 Web 启动/关闭连接池的两个 async 壳 |

调用方向固定为：**调用方 → 门面/薄层 → 仓储 → db → PostgreSQL**。`db/` 不知道
`stores/` 的存在，`stores/` 之间不互相 import。

---

## 二、基础设施层 `db/`

定位：把 PostgreSQL 驱动（`psycopg`）包成一套小的、稳定的内部 API；业务表名、字段名、
业务口径都不出现在这一层。

| 文件 | 定义与职责 |
| --- | --- |
| `config.py` | **全层唯一读取 `PG_*` 环境变量的地方**。优先级：进程环境变量 > 项目根 `.env` 的 `PG_*` 键 > 默认值（`127.0.0.1:5432`、库 `zstock`、用户 `postgres`）。密码无默认值，缺失直接报错。没有"多后端开关"。 |
| `connection.py` | 同步连接池 `psycopg_pool.ConnectionPool` 的唯一管理者，懒初始化（`PG_POOL_MIN/MAX`，默认 1~16），`atexit` 关池。对外：`get_pool()`、`init_storage()`、`close_storage()`、`reset_pool_for_tests()`；取连接/查询快捷函数 `connection()`、`fetch_all`、`fetch_one`、`fetch_scalar`、`execute`、`execute_returning`、`execute_many`；协程桥 `run_sync(fn, *a, **kw)`（`asyncio.to_thread` 跑同步函数，不阻塞事件循环）；隔离会话 `isolated_storage_session(max_size=8)`（ContextVar 覆盖当前池，只属于当前调用链，用完关闭，不碰全局池——给 Web 后端线程池里 `asyncio.run` 的任务用）。 |
| `session.py` | `transaction()`：需要多条写入原子提交时的显式事务上下文（退出提交，异常回滚并翻译错误）。单条语句/批量 upsert 各自已在自己的事务里，只有跨仓储或多步写才需要它。 |
| `bulk.py` | 批量写入助手：`upsert_rows()`（`INSERT ... ON CONFLICT DO UPDATE`，按主键/唯一键覆盖写，是幂等同步的核心）、`insert_rows()`、`copy_rows()`（COPY 大流量灌入）、`encode_jsonb_fields()`。 |
| `errors.py` | 存储层统一错误体系：`StorageError`（基类）、`StorageUnavailableError`（连接/超时/池耗尽，Web 层转 503）、`DuplicateRecordError`（唯一约束冲突）、`RecordNotFoundError`、`DataIntegrityError`；`translate_error()` 把 psycopg 异常翻成上述域错误，上层不接触驱动细节。 |
| `migrate_runner.py` | 极简 schema 迁移执行器：按文件名顺序执行 `schema/*.sql`，已执行的版本记入 `schema_migrations` 表；`apply_schema()`、`schema_status()`。 |
| `schema/001_init.sql` | 建全部表（业务表 + 主键/唯一约束；`ohlcv`、`capital_flow` 按月分区，2000-01 起逐月，另有 default 分区兜底）。 |
| `schema/002_indexes.sql` | 二级索引（数据导入后执行），覆盖门面查询的过滤/排序路径。 |
| `schema/003_factor_dragon_alignment.sql` | 已存在库的升级补丁：给 `factor_dragon` 补 6 个 P3/P4 扩展列，并建唯一约束 `factor_dragon_key (trade_date, sector_code, code)`。新库直接在 `001` 里建好。 |
| `schema/004_capital_flow_derived_and_stock_info_dates.sql` | 已存在库的升级补丁：`capital_flow` 补 4 个派生占比列（`main_net_ratio/main_net_pct/xl_net_ratio/xl_net_pct`），`stock_info` 补 `list_date/delist_date` 可空列。新库直接在 `001` 里建好。 |

不允许的写法：在 `db/` 之外直接 `import psycopg` / `psycopg_pool` / 读 `PG_*` 环境变量 /
自己建连接池。

---

## 三、仓储层 `stores/`

定位：**一个业务域一个模块**，SQL 的实现本体。

统一约定：
- 同步函数是实现本体（纯 SQL + `fetch_*`/`bulk.*`，线程安全，任何线程可直接调）；
  同名 `async` 版本只是 `db.connection.run_sync(同步函数, ...)` 的包装，不写第二份 SQL。
- 入参是基础类型 / dict：日期 `YYYY-MM-DD`，股票代码为规范 6 位字符串（门面先归一）。
- 出参是历史文档口径的 dict（由 `_common.py` 转换）：日期列为 `"YYYY-MM-DD"` 字符串
  （分钟线带时分秒）、`updated_at` 为 naive UTC `datetime`、`Decimal → float`、缺失值 `None`。
- 写入时 `NaN/Inf → NULL`（PG 数值列不存 NaN，读回为 `None`）。
- 出错只抛 `db.errors` 里的域错误；"出错返回 False / {} / []"这类业务兜底放在
  兼容薄层或路由，不在仓储层。

`stores/_common.py`：全层共用的小工具，`to_naive_utc()`、`format_value()`、
`convert_row()`、`convert_rows()`——把 PG 行转成对外的字段形态，保证门面输出与历史口径
逐字段一致。

| 模块 | 业务域 / 表 | 主要职责 |
| --- | --- | --- |
| `market_store.py` | 行情与市场基础数据：`ohlcv`、`capital_flow`、`lhb`、`stock_info`、`sector`、`sector_members`、`fundamental_pershare`、`fundamental_holder` | 读：`ohlcv_rows`/`ohlcv_batch_chunk`（批次×窗口并发子查询）、`latest_trade_date`、`traded_codes`、`trade_dates`、`stock_info`/`all_stocks`/`stock_names`（含"某天应在股票池"的口径）、`capital_flow_one`/`capital_flow_rows`、`lhb_one`/`lhb_rows`、`sector_list`/`sector_members`/`sector_members_batch`、`pershare_rows`/`pershare_field_rows`/`holder_rows`。写：`upsert_ohlcv_records`、`upsert_capital_flow_records`、`upsert_lhb_records`、`replace_sector_source`（按来源整批替换板块及其成分）、`count_ohlcv_day`、`count_capital_flow_day`。 |
| `factor_store.py` | 四类因子：`factor_market`、`factor_sector`、`factor_dragon`、`factor_force` | 读：`factor_market_one`、`factor_sector_rows`、`factor_dragon_rows`、`factor_force_rows`、`factor_range`（区间，带并发上限与重试）；面板查询 `factor_trade_dates`、`factor_panel_rows`（因子评估/截面诊断用）。写：`replace_factor_market`（按 `trade_date` 覆盖）、`upsert_factor_sector_rows`（键 `trade_date, sector_code`）、`upsert_factor_dragon_rows`（键 `trade_date, sector_code, code`）、`upsert_factor_force_rows`（键 `trade_date, code`）、`set_factor_sector_field`（按日按板块只更一个字段）。 |
| `shadow_store.py` | 影子账：`shadow_snapshots`、`shadow_receipts` | 快照按 `trade_date` upsert、按日读、升序列表、`latest_snapshot(before=)`、`previous_snapshot`；回执按 `snapshot_date` upsert、局部合并 `patch_receipt`（盘后回填只写 postmarket 字段，不覆盖早盘已写内容）、按日删除。 |
| `strategy_store.py` | 策略与回测：`strategies`、`backtests` | 策略增删改查（参数以 JSONB 存）、`list_strategies` 只出摘要（名称/版本/因子摘要，不带完整 `params`）；回测记录创建/更新/查询，`list_backtests` 省略 `equity` 大字段。id 为 24 位十六进制随机串。 |
| `job_store.py` | 任务与因子评估记录：`jobs`、`factor_evals` | `upsert_job`、`list_jobs`、`get_job`、`reap_orphan_jobs`（回收进程被杀后卡在运行中的任务）、`mark_job_error`、`prune_scheduled_jobs`（定时任务按 kind 只留最近 N 条）、因子评估记录 `insert/update/get/list_factor_eval*`。 |
| `order_store.py` | 委托单台账：`orders` | 落单与查询：`insert_order_if_absent`、`upsert_order`、`update_order`（部分字段合并）、`update_order_if_status`（带前置状态的条件更新，抢占/迁移状态用）、`claim_order`、`get_order`、`find_by_xt`/`find_by_xts`（按券商委托号反查）、`orders_on_day`/`count_orders_on_day`/`delete_orders_on_day`、`all_orders`/`count_all_orders`。`payload` 为整份订单文档。 |
| `recon_store.py` | 每日对账：`daily_reconciliation` | 一天一条（主键 `trade_date`），`payload` 为日结文档全文；`save_reconciliation`、`get_reconciliation`、`list_reconciliations`、`all_reconciliations`。 |
| `system_store.py` | 系统元数据 / 数据浏览（只读） | `ping`（连通性、版本、服务器时间）、`table_names`、`table_columns`、`table_exists`、`table_count`（大表走 `pg_class.reltuples` 估计，带条件的走超时保护）、`table_stats`、`table_latest_trade_date`、`table_meta`、`query_table`（只读分页浏览，表名/列名必须来自系统目录，SQL 用 `psycopg.sql.Identifier` 拼标识符、值走参数占位符；深分页有 `MAX_SKIP` 上限）。给 `/api/db/*` 与工作台表健康卡用。 |

---

## 四、门面层 `query_service.py`

定位：数据层对外**唯一的查询入口**，进程内单例（`get_data_query_service()`），
不固定持有连接对象，每次用时从仓储/连接池取，避免连接重建后拿着失效引用。
所有方法都返回 `(数据, "postgresql")` 二元组或直接返回数据（第二值是来源标签，仅日志用）；
无数据时抛 `ValueError` 或返回空容器，与历史实现逐一对应。

| 数据 | 方法 |
| --- | --- |
| 行情 | `get_ohlcv`（单只）、`get_ohlcv_batch`（批量，按"股票批次 × 时间窗口"拆并发子查询） |
| 股票列表 | `get_stock_info`、`get_traded_codes_on`、`get_traded_codes_between`、`get_all_stocks`（结合上市/退市日期与当天真有行情的集合取交集，避免未来股票或已退市股票参与历史计算） |
| 资金流 | `get_capital_flow`、`get_capital_flow_recent_days`、`get_capital_flow_range` |
| 龙虎榜 | `get_lhb`（允许查不到）、`get_lhb_recent`、`batch_get_lhb`、`batch_get_lhb_recent` |
| 板块 | `get_sector_list`、`get_sector_stocks`、`get_sector_stocks_batch` |
| 因子 | `get_factor_market`、`get_factor_sectors`、`get_factor_dragons`、`get_factor_forces` 及对应 `*_range`（区间查询有并发上限、按窗口切分、网络类错误重试） |
| 基本面 | `get_all_fundamental_pershare`、`get_all_fundamental_holder`、`get_fundamental_asof`（截至某公告日各股票最新可见指标，严格按公告日截断，不用未来信息） |

约定：查询失败（存储不可用等）抛 `StorageUnavailableError` 等域错误，不返回空结果——
"查询失败"和"真的没有数据"是两件不同的事；龙虎榜等业务上允许缺失的接口按历史口径
返回 `None`。`DataQueryService.reset_instance()` 供测试/子进程隔离用。

---

## 五、兼容薄层 `shadow_store.py` / `strategy_store.py`

`data_management/shadow_store.py` 与 `data_management/strategy_store.py` 是数据层根目录
下的薄封装，不是第二份实现：

- `shadow_store.py`：全同步接口（`save_snapshot / load_snapshot / list_snapshots /
  latest_snapshot / previous_snapshot / save_receipt / load_receipt / list_receipts /
  delete_receipts / patch_receipt`），签名稳定，失败**吞掉异常**并返回 `False / {} / []`
  （调用方多为展示/定时任务，不因读不到快照而崩）；`db` 参数仅为兼容旧调用签名保留，已不使用。
- `strategy_store.py`：在 `stores.strategy_store` 之上做业务操作——新建时缺参数用
  `strategy_params.json` 标准模板深拷贝，再按因子分层（板块/龙头/合力）合并用户指定的
  部分（不是整份覆盖）；列表只返回摘要；时间字段统一输出带 `+00:00` 的 UTC ISO 字符串
  （历史上曾因 naive 时间直接转文本导致前端偏 8 小时）。`db` 参数同样忽略。

---

## 六、生命周期入口 `common/utils/db_utils.py`

只保留三样东西：

- `init_zstock_database()` → `init_storage()`：建池并探活（重复调用安全）。
- `close_zstock_database()` → `close_storage()`：关池（隔离会话内不触碰全局池）。
- `_load_project_env()`：把项目根 `.env` 填进环境变量（不覆盖已存在的值，仅支持简单
  `KEY=VALUE`），给 `premarket_review`、`_base`、`postmarket_1800`、`manual_task_runs`、
  `routers/monitor` 等在读 `.env` 前用。

脚本与 Web 启动时的推荐写法：`await init_zstock_database()` → 业务 → `finally:
await close_zstock_database()`；Web 进程 `main.py` 在 lifespan 启动/关闭时调用一次。

---

## 七、脚本层 `script/`

定位：数据层的**应用编排**，本身不实现查询，全部通过门面/仓储。除同步脚本外都由
运维/夜跑/人工触发。

| 脚本 | 定义 |
| --- | --- |
| `sync_ohlcv.py` | 从本地行情服务（stockdb）同步日线/分钟线到 `ohlcv`，按"代码+交易日+周期"upsert；按股票批次切分，每批丢独立线程并设超时（只"不再等待"，不能杀线程，是已知折中）；**任一批失败即整体失败并抛出**，不允许"大部分成功就算成功"。被 Web 当可取消任务时每批前检查取消。 |
| `sync_capital_flow.py` | 同步资金流到 `capital_flow`；依赖当天行情已写好成交额算换手率（行情缺数据时换手率退化为 0，根因在上游行情）。 |
| `sync_lhb.py` | 同步龙虎榜到 `lhb`。 |
| `sync_sector.py` | 同步板块列表与成分股（按来源 `xtquant` / `stockdb` 分别整批替换 `sector` 与 `sector_members`）。 |
| `nightly_pipeline.py` | 每晚生产流水线：同步行情 → 同步资金流 → 预计算因子 → 生成影子目标仓 → 完整性抽查。前三步各自独立判成败，但**任一步失败就跳过第四步**；影子目标仓的"今天"取沪深300（`399300`）实际同步到的最新交易日，不猜日期；同日已算过不重算；第五步始终执行（最近 10 天每个交易日行情条数是否达最低量）。任意一步失败则整体失败。 |
| `nightly_scheduler.py` | 进程内夜跑调度循环：按设定时间点触发流水线，状态（启用/时间点/上次结果/下次时间）落盘可恢复；处理两种异常留痕——上次停在"运行中"改写为"出错"；"下次时间已过且之后无成功运行"则把下次时间改为"现在"立刻补跑（补跑再失败则记录并告警，不无限重试）。出错立即告警。"立即执行一次"支持等待返回与立即返回两种模式，已在跑则拒绝。 |
| `nightly_pipeline_lock.py` | 夜跑跨进程互斥锁，避免多实例同时写库/写因子。 |
| `audit_db_completeness.py` | 人工体检工具：各表行数、脏数据（缺关键字段）、日期覆盖、交易日缺口、重复记录（有唯一约束的表跳过该项）；按股票组织的核心表抽样逐股核对缺口；大表重复检查只扫最近窗口。每次产出完整报告、精简摘要、问题清单三份文件（`script/output/`）。 |
| `dedupe_fundamental_pershare.py` | 一次性历史清理：`fundamental_pershare` 历史重复记录，优先保留字段更完整的，完整度相同保留更晚写入的；清理后建唯一索引，建索引失败明确报告；支持演练模式（只打印不删）。 |

---

## 八、表清单与写入约定

表（`db/schema/001_init.sql`）：`stock_info`、`sector`、`sector_members`、`lhb`、
`fundamental_pershare`、`fundamental_holder`、`factor_market`、`factor_sector`、
`factor_dragon`、`factor_force`、`ohlcv`（按年分区）、`capital_flow`（按年分区）、
`orders`、`strategies`、`backtests`、`jobs`、`factor_evals`、`shadow_snapshots`、
`shadow_receipts`、`daily_reconciliation`，以及迁移记录表 `schema_migrations`。
后续迁移补了 `trade_calendar`（开市日）和 `trade_calendar_years`（已同步年份）。

幂等靠数据库约束而不是先查后写：
- `ohlcv`：`(code, period, trade_date)`；`capital_flow`：`(code, period, trade_date)`；
  `lhb`：`(code, trade_date)`；`stock_info`：`code`；`fundamental_pershare` 有唯一键；
  `factor_market`：`trade_date`；`factor_sector`：`(trade_date, sector_code)`；
  `factor_dragon`：`(trade_date, sector_code, code)`；`factor_force`：`(trade_date, code)`；
  `orders`：`order_id`（另有 `xt_order_id` 反查索引）；`shadow_snapshots`：`trade_date`；
  `shadow_receipts`：`snapshot_date`；`daily_reconciliation`：`trade_date`。
- 写入统一走 `INSERT ... ON CONFLICT DO UPDATE`（`db.bulk.upsert_rows` 或各仓储的
  `upsert_*`），重复同步只覆盖不堆重复行。

调用方红线：
- 只通过 `query_service`、`shadow_store` / `strategy_store`、`stores.*` 访问数据；
  不在业务代码里 `import psycopg`、不读 `PG_*`、不写 SQL。
- async 上下文里调同步仓储函数要经 `run_sync` / 仓储的 async 包装，不直接阻塞事件循环。
- 测试用 `reset_pool_for_tests()` 隔离连接池；不要在测试里连真实写库。
- 返回值按历史文档口径消费（日期是字符串、`updated_at` 是 naive UTC `datetime`）。

---

## 九、业务语义约定（为什么这样设计）

1. **不隐瞒失败**：数据层的原则是不隐瞒、不猜测、不用看起来正常但实际残缺的结果去掩盖
   问题。数据层只负责把"数据有没有问题"说清楚（缺失、不完整、同步失败），不参与
   "缺了数据该怎么办"这类业务决策——跳过哪只股票、要不要暂停交易，是研究层/策略层/
   执行层自己的规则。
2. **连接与隔离会话**：全局一个同步连接池，首次用时建、之后复用。需要在独立线程/独立
   事件循环里跑数据库任务（Web 后端的可取消任务）时，用 `isolated_storage_session`
   开一个只属于当前调用链的小池，用完关闭，不影响全局池。
3. **行情同步的失败传播**：批次失败会被记下来，整次同步只要有一个失败批次就把整体判定
   为失败并抛异常——否则第二天策略读到旧数据，系统分不清"今天真没新数据"和"同步失败
   没写进去"，这比明确报错更危险。指数同步里沪深300（账户层市场灯号与影子账唯一依赖）
   失败计入整体失败；其余指数只用于展示，缺失仅告警。
4. **夜跑顺序与依赖**：详见 `script/nightly_pipeline.py` 一节；核心是数据不完整时
   宁可不算影子目标仓，也不产出一个看似正常的错误目标。
5. **调度不静默漏跑**：见 `nightly_scheduler.py`；"下次时间已过且没成功跑过"会立刻补跑，
   而不是顺延到下一交易日让缺失永远补不上；出错立即告警，不等第二天开盘风险体检。
6. **审计分级**：流水线里的抽查刻意做得很轻（一次聚合统计），按股票逐只核对的缺口审计
   是独立的人工工具，不放进每晚流水线。
7. **策略与回测记录**：用户操作产生的业务记录，不走同步；模板深拷贝+分层合并，列表
   省略大字段；时间统一 UTC，输出带 `+00:00` 的 ISO 字符串。
