# ZStock 代码审查报告（PostgreSQL 迁移专项）

**审查日期**：2026-12-27
**审查范围**：上次审查（`docs/ZStock-Python-Code-Review-2026-12-17.md`）之后的 24 个提交，核心为 `e5924644` 的 MongoDB → PostgreSQL 全量数据层迁移（`zstock/data_management/db`、`stores`、`query_service.py`、`web/backend` 适配）
**方法**：通读迁移相关模块 + 订单/对账/性能关键链路追踪 + 全量 pytest 分目录执行 + 静态分析（`analyze.py`，933 条原始告警，人工甄别后绝大部分为 SQL 拼接/`from __future__ import annotations` 误报）+ 在 `zstock_ut` 测试库做最小复现

---

## 执行摘要

| 级别 | 数量 | 内容 |
|------|------|------|
| **P0** | 1 | `broker.submit_order` 提交成功后的整包 upsert 会覆盖并发写入的成交明细（数据丢失，已复现） |
| **P1** | 4 | `requirements.txt` 缺 psycopg 驱动；G1 架构门禁缺失 + 测试层 Mongo 残留；测试跨文件日志污染导致组合跑必挂 1 例；Web 仍无鉴权 |
| **P2** | 9 | 大表元信息 `latest_trade_date` 恒为 None；性能采集全量载入订单；点时股票池 fail-open；冗余索引不匹配；日志截断口径不一致；Mongo 文案残留；运行态文件入库；若干死代码/风格项 |

**总评**：PG 迁移整体质量不错——分层干净（`db/` 连接与错误体系 → `stores/` 仓储 → `query_service` 门面），参数化彻底，测试基座有 `zstock_ut` 保护。但订单提交链路有一处**真实资金账本级别的数据丢失风险**（P0，迁移丢掉了旧 Mongo `$setOnInsert` 的保护语义），必须先修再谈上线。

**测试现状**：分目录跑全绿——`data_management + order_management + test/web` 1016 passed；`strategy_management + monitor_management` 500 passed（9 skipped）；`common` 174 passed（1 skipped）；`factor_management` 132 passed（2 skipped）。但四者合跑时 `common` 会挂 1 例（跨文件日志状态污染，见 P1-3），属真实缺陷而非偶发。

---

## P0 —— 必须在上线前修

### P0-1 `submit_order` 提交成功后的整包 upsert 覆盖并发成交明细

**位置**：`zstock/order_management/broker.py:553`（读快照 `prev`）、`:617-638`（提交成功后写回）、`zstock/data_management/stores/order_store.py:38-42`（`_UPSERT_SQL`）、对照 `broker.py:1037-1043`（`on_trade` 写成交）

**机制**：
1. `submit_order` 在发单前 `prev = await order_store.get_order(order.order_id) or {}` 取了一份订单快照（含 `fills`、`commissions`、`filled_volume`、`created_at`）。
2. 桥受理（拿到 `xt_order_id`）后，执行 `order_store.upsert_order(order_id, {... "status": "pending", "commissions": commissions, "filled_volume": prev.get("filled_volume") or 0, "fills": prev.get("fills") or []})`。
3. 而 `upsert_order` 的 SQL 是 `ON CONFLICT (order_id) DO UPDATE SET payload = orders.payload || EXCLUDED.payload`——顶层浅合并，**数组整体替换**。
4. 桥同步/快速回调（或轮询线程）可能在 `get_order` 之后、这次 upsert 之前就已经调用了 `on_trade`，把 `fills` 追加进去、`filled_volume` 累加、`status` 推到 `partial_filled/filled`。随后这次 upsert 用陈旧快照整体盖掉 `fills/commissions/filled_volume`，并把 `status` 退回 `pending`。

旧 Mongo 实现用 `$set` + `$setOnInsert: {"fills": []}` 保护过这点（只在新建时初始化，不覆盖已有成交）。迁移到 PG 后注释虽然写着「绝不覆盖已有值」（`broker.py:634-635`），但实现是把「读快照 → 整包写回」当成了「不覆盖」，在并发下不成立。

**复现**（`zstock_ut` 库，已清理演示数据）：
- 预先写入订单并模拟一笔成交：`fills=[{...200股}]`、`filled_volume=200`、`status=partial_filled`
- 执行 `submit_order` L617 那次 upsert 的同形 payload → 结果 `fills=[]`、`filled_volume=0`、`status=pending`

**影响**：真实成交记录丢失 → `current_positions` 少算持仓、影子账对账差异、`performance.py` 统计失真；若 `status` 退回 `pending`，还可能被轮询/补发逻辑当成未成交再次处理。

**修复方向（任选其一，推荐 A）**：
- **A. 写回改为 CAS + 数据库端补键**：提交成功后不再整包 upsert，改为 `update_order_if_status(order_id, "submitting", {...})`（或 `status IN ('created','submitting')`）只推进状态与 `xt_order_id/submitted_at`；`created_at` 用 SQL 侧 `COALESCE(payload->>'created_at', %s)`；`fills/filled_volume` 根本不要出现在这次更新里（它们在 `insert_order_if_absent`/`claim_order` 时已经初始化，或在 `on_trade` 里维护）。
- **B. 数组字段从 SQL 侧合并**：`commissions` 用 jsonb 按 `commission_id` 合并（`jsonb_set` / `||` 到对应下标），`fills` 完全不写。
- 无论哪种，都不应再从 Python 侧读出的旧快照里携带 `fills/commissions/filled_volume/status` 回写。

---

## P1 —— 上线前应修

### P1-1 `requirements.txt` 缺 PostgreSQL 驱动

`requirements.txt` 只有 pandas/akshare/numpy/scipy/matplotlib/pydantic/requests/pytest/fastapi/uvicorn[standard]。迁移提交删掉了旧的两行 Mongo 依赖，但没有补 psycopg。`zstock/data_management/db/connection.py` 等 9 个文件直接 `import psycopg` / `from psycopg_pool import ...`，当前能跑全靠本机 `.venv` 里手工装过（实测 psycopg 3.3.11 / psycopg_pool 3.3.4）。按 requirements 新建环境 → 启动即 `ModuleNotFoundError`。

**修复**：加入 `psycopg[binary]>=3.2`、`psycopg-pool>=3.2`；顺带把 `pytest` 拆到 `requirements-dev.txt`，并固定版本区间。

### P1-2 G1 架构门禁未落地，测试层仍有 Mongo 残留

`docs/pg_migration_plan.md:31` 定义 G1 验收为「除 `zstock/data_management/` 外全仓无 pymongo/motor/bson/psycopg import，架构测试 `test/architecture/test_storage_boundary.py` 通过」。现状：
- `test/architecture/` 目录不存在，该门禁测试没有落地；计划文档仍标「草案（待评审）」，实施结果未回填。
- 违反项（运行代码本身干净，测试层残留）：
  - `test/web/test/test_api_small.py:12` `from bson import ObjectId`（且文件内未使用）
  - `test/zstock/data_management/test/conftest.py:114,123` 使用 `bson.ObjectId`；整段 `FakeCursor/FakeCollection/FakeMongoDB/FakeDatabaseService` + `_match`（约 300 余行）已无任何用例引用，是迁移遗留死代码
- 风险：没装 bson 的干净环境里这两处会直接 ImportError；死代码增加测试层维护成本。

**修复**：删掉 bson import 与 Mongo 假实现；补上架构测试（可简单到 AST 扫 import + 白名单目录），把 G1 固化。

### P1-3 测试跨文件污染：组合执行必挂 `test_cn_step_and_step_log_convention`

**最小复现**（两步，稳定复现）：
```
pytest "test/zstock/strategy_management/test/test_overnight_backtest.py::test_logging_helpers" \
       "test/zstock/common/test/test_job_context.py::test_cn_step_and_step_log_convention"
→ 1 failed, 1 passed
```
**根因**：`test_overnight_backtest.py:175 test_logging_helpers` 直接调用生产函数 `_quiet_loggers()` 和 `_setup_logging()`，两者修改进程全局状态且用例没有恢复：
- `_quiet_loggers()`（`overnight_backtest.py:135-139`）把 `"zstock"`、`"zstock.strategy_management"` 等 logger 级别设为 `ERROR(40)` → `zstock.common.job_context` 的 logger 有效级别也变成 40，`jc.log_step/step_start/step_end` 的 INFO 记录被丢弃 → `caplog.text == ''`，断言失败。
- `_setup_logging()` → `setup_logging()`（`zstock/common/logging_setup.py:282-285`）会清空 root 上所有 handler 并换成 StreamHandler + 指向 `tmp_path` 的 FileHandler，用例结束后这些 handler（指向已删除临时文件）仍挂在 root 上。
- 实测脚本确认：调用后 `zstock` logger level=40，root.handlers=`[StreamHandler, FileHandler]`。

**修复**：该用例用 `monkeypatch` 隔离（保存并恢复 `root.handlers`、`root.level`、相关具名 logger 的 `level`），或让 `_quiet_loggers/_setup_logging` 接收可注入的 logger 集合；断言只验证文件被创建，不必真改全局 logging。

### P1-4 Web 后端仍无 API 鉴权（延续上次审查）

`web/backend/main.py` 无鉴权中间件/依赖；`web/backend/routers/db_browser.py` 的 `/api/db/status|tables|tables/{name}/meta|query` 与订单、任务、策略路由全部裸奔；CORS 仅限制 `localhost:5173` 只能防浏览器跨域，防不了本机其它进程或局域网直连。`/api/db/query` 支持任意表 + filter JSON 分页读，迁移后可直接读到订单/持仓/账户相关表。静态分析报的 7 条 critical security 经核对全是 `pgsql.Identifier` + `%s` 参数化的误报（SQL 拼接为常量片段），**唯一真实安全缺口仍是鉴权**。

**修复**：最低成本是 `uvicorn` 绑定 `127.0.0.1` + 一个简单 Bearer token 依赖（FastAPI `Depends`），或仅对写操作与 `/api/db/*` 加鉴权。

---

## P2 —— 建议排期修

### P2-1 大表元信息 `latest_trade_date` 恒为 None，与数据健康页口径不一致
`zstock/data_management/stores/system_store.py:283`：
```python
latest = table_latest_trade_date_sync(table) if count and count < 2_000_000 else None
```
但 `table_latest_trade_date_sync`（L237-250）本身就是为大表写的「索引友好 SQL」（`_LATEST_SQL` 对 ohlcv/capital_flow 有专门查询），`table_stats_sync`（L272）也没有这个 guard。结果 `/api/db/tables/ohlcv/meta` 对 >200 万行的表永远返回 `latest_trade_date=None`，前端 `web/frontend/src/pages/DataBrowsePage.tsx:331` 因此不显示「最新 {日期}」，而数据健康页却显示得出，同一指标两套口径。建议去掉该 guard。

### P2-2 性能统计把全量订单载入内存（相对 Mongo 版本的内存回归）
`web/backend/performance.py` `_iter_order_batches` 由旧 Mongo 的 `_id` 键集分页（批内内存恒定）改为 `order_store.all_orders(limit=max_scan+1)` 一次性把全部订单读进列表再 yield。订单量长期累积后内存随总量线性增长，`OrderScanTruncated`（扫描超限截断）逻辑虽保留但峰值已不在原地。建议给 `order_store` 加 `ORDER BY order_id/created_at` 的 keyset 分页接口（`after_id, limit`），恢复常量内存。

### P2-3 点时股票池在「当日无行情」时 fail-open
`zstock/data_management/query_service.py:358-361`：`traded = await self.get_traded_codes_on(td)`，随后 `if traded:` 才做交集；而 `get_traded_codes_on`（L293-306）出错时返回 `[]`。结果是：非交易日、当日行情未同步、或 PG 查询异常时，`as_of` 过滤被整段跳过，返回全量 `stock_info`（含尚未上市/已退市/停牌无数据的票），静默退化，无日志无异常。`list_date/delist_date` 目前只是占位（`004_*.sql:9-10` 注释承认无权威数据源），起不到兜底作用。建议 `traded` 为空时显式失败或回退到区间 `get_traded_codes_between(as_of-窗口, as_of)`，并打 warning。

### P2-4 订单列表的 status 过滤走不到索引
`zstock/data_management/stores/order_store.py` `list_orders_sync` 的过滤条件用 `payload->>'status'`，`002_indexes.sql` 只对顶层冗余列 `orders(status)` 建了索引，表达式查询用不上。订单表目前小，不紧急；但若数据浏览/列表按状态频繁筛选，建议加 `CREATE INDEX ... ON orders ((payload->>'status'))` 或过滤条件改走顶层列。

### P2-5 任务日志落库仍按 200 行截断，与内存 2000 行不一致
`web/backend/job_persist.py`：`"logs": list(job.logs or [])[-200:]`。进程内 job 保留 2000 行，落库只留末 200 行；重启后从库恢复的任务日志会突然变短。属迁移遗留口径不一致，建议统一常量或将截断放到读取端。

### P2-6 Mongo 文案/路径残留（会误导使用与排障）
- 文档：`zstock/README.md:19` 架构图仍写 `Redis + MongoDB`；`web/README.md:3,25,43` 整篇仍描述「订单落 MongoDB / Mongo 只读 / Mongo 集合」；`docs/ZStock控制台设计文档.md:123,139,143,147,153` 仍写「测试 Mongo / 列出全部集合」。
- 接口文案：`web/backend/routers/orders.py:97` `ref["snapshot_file"] = f"zstock_shadow_snapshots/{trade_date}"`，仍是旧 Mongo 集合名（现为 PG `shadow_snapshots` 表），且会直接展示给前端。
- 代码注释：`broker.py:603`、`orders.py`、`job_store.py`、`shadow_store.py` 等仍写 `zstock_orders/zstock_jobs/zstock_shadow_*` 集合语义。
- 另：`orders.py:8` `Depends` 导入未使用。

### P2-7 运行态文件与日报产物入库，导致工作区长期 dirty
被 git 跟踪的运行态文件 3 个：`zstock/data_management/script/output/nightly/scheduler_state.json`、`zstock/monitor_management/script/output/scheduler_state.json`、`zstock/strategy_management/script/output/runtime_state.json`；另有 `zstock/factor_management/script/factor_compare_report_20261227.md`、`factor_evaluation_report_2024_2025_2026_20261227.md` 两份当日日报入库。本次审查时 `git status` 已显示这两份日报被今日 16:14 的定时任务改写为 dirty。建议运行态与带日期产物移出跟踪并加入 `.gitignore`（保留模板/示例即可）。

### P2-8 小项 / 代码质量
- `zstock/data_management/stores/shadow_store.py` `_PATCH_RECEIPT_SQL` 的 `ON CONFLICT DO UPDATE` 未同步冗余列 `execution_date`（只改了 payload）。
- 兼容层 `zstock/data_management/shadow_store.py` 写失败返回 `False/{}/[]`，调用方无法区分「没有数据」与「写失败」，建议至少打日志或抛出。
- `zstock/data_management/db/connection.py`：`_global_pool_lock = __import__("threading").Lock()` 写法反常规（像是绕循环导入），建议顶部正常 import threading 并加注释说明原因。
- 静态分析 933 条告警中，37 条 minor correctness 为宽泛 `except Exception` 吞异常（`query_service` 多处 `except Exception → return []/ValueError` 即属此类，见 P2-3）；1 条 `pickle.load` 位于 `grid_search_real.py:679` 读本进程临时缓存 `.pkl`，本地低风险；其余绝大多数为 SQL 白名单误报与 `from __future__ import annotations` 未使用告警。

---

## 测试与验证记录

| 范围 | 结果 |
|------|------|
| `test/zstock/data_management` + `test/zstock/order_management` + `test/web` | 1016 passed（19 warnings，均来自一个 subprocess 读取线程的 UnicodeDecodeError 警告） |
| `test/zstock/strategy_management` + `test/zstock/monitor_management` | 500 passed，9 skipped（junit 0 failure） |
| `test/zstock/common` 单独 | 174 passed，1 skipped（耗时约 206s，多数是超时类用例） |
| `test/zstock/factor_management` | 132 passed，2 skipped |
| 前三者合并（674） | 1 failed：`test_cn_step_and_step_log_convention`（P1-3，已最小复现） |
| P0 复现 | `zstock_ut` 库写入演示行验证后已 `DELETE` 清理（1 row） |

说明：本机测试环境有退出钩子拦截临时目录批量清理，pytest 全绿时退出码仍可能是 1（stderr 提示 `SAFE_DELETE_BULK_CONFIRM_REQUIRED`），判断结果以 junit/failure 统计为准。

## 建议修复顺序
1. P0-1 订单提交 upsert 并发覆盖（当天修，补一条并发场景单测：先写 fills 再走 submit 成功分支，断言 fills 保留）。
2. P1-1 requirements 依赖 + P1-3 测试隔离（两处都是小改动，直接影响可复现构建与 CI 绿）。
3. P1-4 鉴权（至少绑定回环 + token）。
4. P1-2 架构门禁 + 清测试层 Mongo 残留。
5. P2-1 / P2-3 两处逻辑口径，随后 P2-2 性能分页，其余文档/卫生项随手清理。

---

## 修复记录（2026-12-27，P1 与 P2 全部项）

> P0-1 未在本次修复范围（用户要求修 P1+P2），仍待处理。以下为已落地改动与回归结果。

| 项 | 改动要点 | 涉及文件 |
|---|---|---|
| P1-1 | `requirements.txt` 补 `psycopg[binary]>=3.2`、`psycopg-pool>=3.2`；`pytest` 拆到新建 `requirements-dev.txt`（`-r requirements.txt` + `pytest`） | `requirements.txt`、`requirements-dev.txt`、`README.md` |
| P1-2 | 新增 G1 架构门禁（AST 扫描全仓 `.py` import：`pymongo/motor/bson/gridfs` 全仓禁止，`psycopg/psycopg_pool/asyncpg/sqlalchemy` 仅允许 `zstock/data_management/`，含扫描器自检与防空转）；删除 `test/zstock/data_management/test/conftest.py` 中约 360 行 Mongo 内存驱动假实现（`_match/FakeCursor/FakeCollection/FakeMongoDB/FakeDatabaseService` 及 `bson.ObjectId`），保留有效 fixture；删除 `test/web/test/test_api_small.py` 未用的 `bson` import；`docs/pg_migration_plan.md` 状态改为「已落地」并更新 G1 验收说明 | `test/architecture/test_storage_boundary.py`、`test/zstock/data_management/test/conftest.py`、`test/web/test/test_api_small.py`、`docs/pg_migration_plan.md` |
| P1-3 | `test_overnight_backtest.py::test_logging_helpers` 用 try/finally 保存并恢复 root logger 的 handlers/level 及 `_quiet_loggers` 触及的具名 logger level；原二文件最小复现（1 failed 1 passed）已变 2 passed | `test/zstock/strategy_management/test/test_overnight_backtest.py` |
| P1-4 | 新增 `web/backend/auth.py`：配置 `WEB_API_TOKEN`（环境变量优先，其次 `.env`）时校验 `X-API-Token`（`hmac.compare_digest`，失败 401）；未配置时仅允许本机回环来源（`127.0.0.1/::1/localhost/testclient`），其它 403；`/api/health` 与 `OPTIONS` 免鉴权；`main.py` 在 CORS 之前注册鉴权中间件（让 401/403 也带 CORS 头）并在未配置 token 时启动告警；前端 `api.ts` 自动附带 `VITE_API_TOKEN` 对应请求头；`vite.config.ts` dev `host` 由 `0.0.0.0` 收窄为 `127.0.0.1`；`.env.example`/`README.md`/`web/README.md` 增说明；新增 `test/web/test/test_auth.py`（8 个用例） | `web/backend/auth.py`、`web/backend/main.py`、`web/frontend/src/api.ts`、`web/frontend/vite.config.ts`、`.env.example`、`README.md`、`test/web/test/test_auth.py` |
| P2-1 | `system_store.table_meta_sync` 去掉 `count < 2_000_000` 限制，大表也返回 `latest_trade_date`（与 `table_stats_sync` 口径一致，走索引友好 SQL） | `zstock/data_management/stores/system_store.py` |
| P2-2 | `order_store` 新增键集分页 `page_orders_sync/page_orders`（`(created_at, order_id)` 行值游标）；`performance._iter_order_batches` 改为按 `_ORDER_BATCH_SIZE` 分页流式产出（保持 `OrderScanTruncated` 与恰好等于上限不误报）；`daily_reconciliation.check_order_scan_integrity` 同步改为分页计数；`test/store_fakes.py::FakeOrderStore`、`test_performance.py`（补多页用例）、`test_invariants.py::_OrderStoreStub` 同步 | `stores/order_store.py`、`web/backend/performance.py`、`web/backend/daily_reconciliation.py`、`test/store_fakes.py`、`test/web/test/test_performance.py`、`test/web/test/test_invariants.py` |
| P2-3 | `query_service.get_all_stocks(as_of)` 改 fail-closed：PIT 交集查询失败或当日 traded 为空时抛 `ValueError`（带原因），不再跳过交集返回全市场；抽出 `_fetch_traded_codes` 供严格/宽松两条路径复用（`get_traded_codes_on` 仍保持失败返回 `[]`）；更新 `test_query_gaps.py` 断言并补「当日无行情」用例 | `zstock/data_management/query_service.py`、`test/zstock/data_management/test/test_query_gaps.py` |
| P2-4 | `order_store.list_orders_sync` 的 status 过滤改走顶层冗余列 `status`（命中 `002_indexes.sql` 的 `orders_status` 索引；该列由 `_refresh_columns` 与 payload 同事务维护） | `stores/order_store.py` |
| P2-5 | 新增 `job_persist.JOB_LOGS_MAX = 2000`，落库截断与 `routers/jobs.py` 返回统一使用；更新 `test_job_persist.py`（250 条全保留 + 超 2000 截断用例） | `web/backend/job_persist.py`、`web/backend/routers/jobs.py`、`test/web/test/test_job_persist.py` |
| P2-6 | 更新 `zstock/README.md`、`web/README.md`、`docs/ZStock控制台设计文档.md` 的 Mongo 文案为 PostgreSQL；`routers/orders.py` `snapshot_file` 改 `shadow_snapshots/{date}`（同步测试断言）、删未用 `Depends`；清理 `broker.py/orders.py/job_store.py/daily_trading_summary.py/limit_order_audit.py/shadow_rebalance.py/job_scripts(_base/intraday_0930/morning_broker_check/postmarket_1800)/order_management/doc/README.md` 的 `zstock_orders/zstock_jobs/zstock_shadow_*` 旧集合名 | 多文件（文档/注释/接口文案） |
| P2-7 | `git rm --cached` 3 个运行态 state json 与 42 份 `factor_compare_report_*` / `factor_evaluation_report_*` 日报（磁盘文件保留）；`.gitignore` 增加因子日报通配规则 | `.gitignore` + git index |
| P2-8 | `stores/shadow_store.py::_PATCH_RECEIPT_SQL` 冲突更新时同步 `execution_date` 冗余列（参数化 `_normalize_day`，非法值不炸 cast）；兼容层 `shadow_store.save_receipt` 缺 `snapshot_date` 补 error 日志；`db/connection.py` 顶部正常 `import threading` | `stores/shadow_store.py`、`zstock/data_management/shadow_store.py`、`zstock/data_management/db/connection.py` |

### 回归结果（2026-12-27）

- 全量 `pytest test -q --no-header --junitxml=.workbuddy/junit_full.xml`：**1830 passed, 12 skipped, 0 failed**（含新 `test/architecture` 3 条、`test_auth.py` 8 条；原 P1-3 跨文件污染失败已消失，`strategy_management + monitor_management + common` 组合运行通过）。
- 修复前对照：同一环境审查时合并跑为 1 failed（`test_cn_step_and_step_log_convention`），分目录合计 1822 passed / 12 skipped；新增用例后共 1830。

### 追加（2026-12-27 晚）：桥日志下游改读新路径

QMT 桥日志已改为按自然日分文件写入 `D:/GJZQqmt/logs/http_bridge/<YYYY-MM-DD>.log`，本仓库下游同步完成：

| 位置 | 改动 |
| --- | --- |
| `zstock/monitor_management/collectors.py` | 删除旧单文件常量 `QMT_BRIDGE_LOG`，改为目录常量 `QMT_BRIDGE_LOG_DIR = Path(r"D:/GJZQqmt/logs/http_bridge")`（对齐桥的 `LOG_DIR`）；新增 `_resolve_bridge_log(date_prefix)`：传日期时只认当天 `<YYYY-MM-DD>.log`（不回落其它日期），不传时取目录内文件名排序最新的 `*.log`；`_tail_bridge_errors` 复用该解析，返回值补 `file` 字段，文件缺失时 `error` 指向期望的当日文件或目录 |
| `web/backend/job_scripts/intraday_0930.py` | 9:15 委托核对两处告警文案由 `D:/GJZQqmt/http_bridge.log` 改为 `D:/GJZQqmt/logs/http_bridge/{day}.log` |
| `test/zstock/monitor_management/test/test_collectors.py` | 4 处 monkeypatch 改 `QMT_BRIDGE_LOG_DIR` + `<日期>.log` 布局；新增「传日期读当日文件且不回退」「不传日期取最新文件」2 条用例 |
| `test/web/test/test_job_scripts.py` | 告警文案断言改 `logs\http_bridge\2026-12-18.log` |

回归：`test/zstock/monitor_management` 84 passed；`test/web/test/test_job_scripts.py` 207 passed；全量 `pytest test` 共 1844 例（**1832 passed, 12 skipped, 0 failed**）。全仓已无 `http_bridge.log` / `QMT_BRIDGE_LOG` 引用（历史 premarket 产物与 2026-12-17 旧审查报告除外）。
