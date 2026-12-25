# ZStock 全量 Python 代码审查报告

**审查日期**：2026-12-17  
**目标**：实盘上线前（约 2026-12-25）工程化评估  
**范围**：`zstock/`（94）、`web/backend/`（40）、`test/`（157），合计约 **291** 个 `.py`（不含 `.venv`）  
**方法**：模块级通读 + 入口/调度/执行链路追踪 + 测试目录对照（非逐行形式化证明）

---

## 执行摘要

| 维度 | 评级 | 说明 |
|------|------|------|
| 架构分层 | **A-** | 数据→因子→策略→执行清晰；Web 编排与 `zstock` 核心边界明确 |
| 实盘一致性 | **B+** | 影子账为下单单一数据源；API 与 09:25 早盘路径已对齐（`pipeline_for_shadow_live_submit`）；仍依赖夜跑成功与日历语义 |
| 数据管道 | **B** | 夜跑链路完整；stockdb GUI 与 Windows 特化较强 |
| 风控与执行 | **B+** | 涨跌停钳制、跌停不买、日内浮盈保护、午盘限价偏移；QMT 状态码需实盘核对 |
| Web/运维 | **B** | 七任务内嵌调度；**无 API 鉴权**，局域网暴露有风险 |
| 测试 | **A-** | 157 个测试文件，管道/经纪/任务覆盖厚；少量联网 flake |
| **上线就绪** | **有条件通过** | 见 §9 检查清单 |

**结论**：代码质量达到「小团队量化实盘」水准，决策链与文档（`strategy_params.json` SSOT、`zstock/README.md`）一致度高。上线前必须完成：夜跑与影子账日更验证、模拟盘 QMT 状态映射核对、Web 仅本机或加鉴权、全量 pytest 稳定绿。

---

## 1. 架构与模块边界

### 1.1 分层（`zstock/README.md`）

```
L0 monitor_management  → 盘前体检、事件、企微、LLM
L1 data_management       → Mongo 同步、查询、夜跑流水线
L2 factor_management     → 因子计算与预计算写入
L3 strategy_management   → StrategyPipeline、三 sleeve、MarketBook
L4 order_management      → 订单生成、QMT 执行、对账
web.backend              → FastAPI、7 定时任务、控制台
```

**依赖方向**（单向，合理）：

- `web.backend` → 全部 `zstock` 域包
- `strategy` → `factor` + `data` + `common`
- `order` → `common` + QMT 桥
- `test` → `zstock` + 部分 `web.backend`

**关键设计**：日内编排（09:30 分钟任务、14:00 撤挂、14:56 尾市）在 **Web 层**；`zstock.order_management` 负责**单次** `OrderManagementPipeline.execute_full_pipeline`。职责在 `order_management/pipeline.py` 文档中写明，避免重复实现。

### 1.2 配置单一来源

- `zstock/common/config/strategy_params.json` + `strategy_config.py`：`load_strategy_params`、`build_runtime_config`、`resolve_active_factors`。
- 策略参数禁止在业务层硬编码（管道读 runtime config）。

### 1.3 重复/遗留模块（有意保留）

| 项 | 说明 |
|----|------|
| `nightly_scheduler.py` vs `nightly_2000.py` | 旧 CLI 废弃，类保留给测试/state 路径 |
| `premarket_scheduler.py` vs `premarket_0800.py` | 同上 |
| 双 `pipeline.py` | 策略管道 vs 订单管道，非重复 |

---

## 2. 数据管道（L1）

### 2.1 组件

| 模块 | 职责 |
|------|------|
| `query_service.py` | OHLCV、资金流、因子读 Mongo |
| `sync_ohlcv.py` / `sync_capital_flow.py` / `sync_lhb.py` | stockdb/AKShare → Mongo |
| `precompute_factors.py` | 因子预计算 |
| `audit_db_completeness.py` | 覆盖率抽查 |
| `stockdb_utils.py` | `数据更新.exe`、manifest 空闲检测、孤儿进程清理 |
| `nightly_pipeline.py` | 步骤 0–6 编排 |
| `nightly_pipeline_lock.py` | 跨进程文件锁，6h 过期 |

### 2.2 夜跑流水线（`nightly_pipeline.py`）

1. **stockdb 更新**（可 `--skip-data-update`）；**最长 300s**（`DATA_UPDATE_MAX_WAIT_SECONDS`）。
2. sync OHLCV / 资金流 / 龙虎榜（龙虎榜失败不阻断影子）。
3. 因子预计算。
4. **影子快照** `write_shadow_snapshot`：signal 日为行情截止日，**文件名为下一工作日**。
5. 完整性抽查（近 10 日）。

**事故驱动注释**（2026-12-15）：未跑 stockdb 更新导致「六步成功但数据是 T-1」——现已在步骤 0 强制更新 + 抽查。

**Windows 特化**：`closed_after_idle` + `returncode=1` 不视为失败（GUI 被 taskkill）。

### 2.3 风险点

- **环境绑定**：stockdb 路径、QMT 桥日志 `D:\GJZQqmt\...` 硬编码于 `collectors.py`。
- **龙虎榜**：因子权重外仍影响 `ok` 告警——运维需区分「影子成功但整体 ok=false」。
- **MCP stockdb-native**：本会话连接失败，不影响代码结论，部署需单独验证本地 stockdb。

---

## 3. 因子层（L2）

### 3.1 结构

- **门面**：`factors_dragon.py`、`factors_force.py`、`factors_sector.py`、`factors_market.py`、`factors_etf.py`、`factors_low.py`。
- **注册**：`registry_bootstrap.py` 加载全量因子元数据。
- **预计算**：`factor_management/script/precompute_factors.py`（夜跑步骤 4 调用）。

### 3.2 与策略的契约

- `StrategyPipeline` 通过 `SignalFunnelMixin` / `compute_signals` **优先读预计算**；回测与 API 共用打分路径（`signal_service.py` 文档）。
- `factor_spec` 实体与 `resolve_active_factors`（factor_decay）控制当日生效画像。

### 3.3 研究脚本（低耦合）

`research_*.py`、`build_conditional_universe_and_eval.py` 等为 CLI 研究入口，不参与实盘热路径。

---

## 4. 策略与风控（L3）

### 4.1 核心：`StrategyPipeline`（`pipeline.py`）

流程：取数 → 情绪（CSI300 120 日均线红黄绿）→ 风格 → 板块/龙头/合力 → Book 账户 → 三 sleeve 合成 → 换手/止损/回撤刹车。

**三 Sleeve**（`sleeve_combine.py`）：

1. **截面主板**（`strategy_section/`）：universe、funnel、selection、rank_hold、turnover_controller。
2. **行业 ETF 轮动**（`strategy_etf/`）。
3. **低波**（`strategy_low/`）：债/金/行 ETF。

### 4.2 实盘状态：`live_target.py`

- `run_daily_target` → `StrategyPipeline.execute_full_pipeline`。
- `runtime_state.json`：跨日买入确认、黄金冷却等（实盘进程不连续）。
- `write_shadow_snapshot`：`signal_trade_date` + 标签日 `trade_date`；**上一交易日影子持仓**传入 `current_positions`（2026 起修复：否则止损/换手在影子层从未生效）。

### 4.3 回测与网格

- `script/backtester.py`、`overnight_backtest.py`、`grid_search_real.py` 等体量大，测试覆盖 **`../test/zstock/strategy_management`**（55 文件）最重。

---

## 5. 订单与经纪（L4）

### 5.1 `OrderManagementPipeline`

目标持仓 → `OrderGenerator` → `ExecutionStrategy` → `XtQuantExecutor` → 有限轮询对账（减轻假阳性 failed）。

### 5.2 `broker.py`（QMT HTTP 桥）

- **状态映射**：`_XTQUANT_STATUS_CODE` + 中文别名；未知状态 **不猜测**（返回 None）。
- **行情陈旧**：`_quote_date_is_stale` 支持 epoch 毫秒与 timetag 字符串（2026-12-09 桥字段核实）。
- **涨跌停**：`clamp_price_to_limits`；`quote_at_limit_down_for_buy` → **拒绝买入**。
- **`poll_broker_reports`**：批量 Mongo `$in` 查 managed id；两轮解析优化。
- **`allow_mock`**：Web 早盘/下单默认 `False`。

### 5.3 日内逻辑（Web）

- `order_management/timing.py` + `web/backend/job_scripts/intraday_book.py`：5% 激活浮盈保护、峰值回撤 4% 卖出。
- 午盘 `noon_1400.py`：`±0.2%` 限价偏移 + 涨跌停钳制。

---

## 6. Web API、影子账与七项定时任务

### 6.1 应用入口 `main.py`

- Mongo 初始化、`job_persist.reap_orphan_jobs`、启动 **7 个 `JobScheduler`**（`ALL_SCHEDULERS`）。
- CORS：需确认仅开发用宽开放（读 `main.py` 中 `CORSMiddleware`）。
- **无全局认证**：`deps.get_db` 仅检查 Mongo；`mongo_browser` 可对任意集合查询（含 JSON `filter`）。

### 6.2 影子账日历语义（关键）

| 时刻 | 行为 |
|------|------|
| T 日 20:00 夜跑 | 日志 `logs/nightly_pipeline/{T}.log`；影子文件 **`shadow/{下一工作日}.json`**，`signal_trade_date=T` |
| T+1 日 08:00/09:25/盘中 | 读 **`shadow/{T+1自然日}.json`**，校验 `trade_date` 与文件名一致 |
| 盘前系统日志 | **昨晚** `logs/nightly_pipeline/{T}.log`（`calendar_yesterday`） |

实现锚点：`collectors.py`（`calendar_today` / `label_day_after_signal_day`）、`_base.load_shadow_for_calendar_day`、`signal_service._targets_from_shadow_snapshot`（拒绝 signal 落后于最新行情日）。

### 6.3 七任务一览

| 任务 | 脚本 | 要点 |
|------|------|------|
| 08:00 盘前 | `premarket_0800.py` | `premarket_review`：当天 shadow + 昨晚夜跑日志 + AI/企微 |
| 09:25 早盘 | `morning_0927.py`（历史文件名） | shadow 下单、不对账提交、`output/morning/<日>.md` 报告 + rebalance 回执 |
| 09:30–14:55 | `intraday_0930.py` | 每分钟浮盈保护；**9:30–9:36 首拍** `morning_broker_check` 核对 9:25 单是否进柜台 |
| 14:00 午盘 | `noon_1400.py` | 撤未成交 + 限价重挂 |
| 14:56 尾市 | `tail_1456.py` | 避险/撤单逻辑（与文档一致） |
| 18:00 盘后 | `postmarket_1800.py` | 复盘：shadow + 当日订单 → AI |
| 20:00 夜跑 | `nightly_2000.py` | `nightly_pipeline` + 文件锁 |

### 6.4 `JobScheduler`（`_base.py`）

- 状态 JSON 原子写、进程内锁、孤立 Mongo 会话（`run_async_with_isolated_db`）修复 asyncio 循环错绑。
- `log_payload`：结构化现场日志，利于事后归因。

### 6.5 控制台功能

- `signal_service.execute_orders`：**仅影子账**，独立 `logs/order_execute/`。
- `orders` 路由：`stock_name` 解析链 `stock_names.py`。
- `limit_order_audit.py` / `daily_trading_summary.py`：限价与 L1 跟踪误差审计。
- `data` 路由：含指数同步入口（与产品需求「同步指数」对齐）。

---

## 7. 监控（L0）

- `premarket_review.py`：收集 → `llm_client` → `wecom_sender`。
- `event_log.py`：`event_source` 包装任务（盘中/午盘等）。
- `alerts.py`：异常推送（与订单 failed 假阳性治理相关）。

---

## 8. 测试与工程质量

### 8.1 规模

- **157** 测试文件，镜像 `zstock/*` + `web`。
- 重点：`test_strategy_management`（管道/回测）、`test_order_management`（broker/poll）、`test/web/test_job_scripts.py`（调度 CLI）。

### 8.2 优点

- 影子日语义、夜跑锁、poll_broker_reports、signal shadow orders 有专测。
- `conftest.py`、monkeypatch 状态路径，减少仓库内 JSON 依赖。

### 8.3 已知薄弱点

| 项 | 说明 |
|----|------|
| `test_can_run_as_module_help` | 全量 pytest 偶发失败；建议 in-process `main(["--help"])` 或固定 `PYTHONPATH` |
| `test_fetch_sector_stocks` | 联网限流 → skip |
| QMT 真实状态码 | 单测 mock 为主；**模拟盘首单**须核对 `未知订单状态` 日志 |
| E2E | 无浏览器级全链路；依赖手工/模拟盘 |

### 8.4 静态质量

- `zstock` / `web/backend` 内 **无 TODO/FIXME** 扫描命中（维护靠注释型「事故记录」）。
- 注释密度高，利于 onboard，但部分历史决策需读 `docs/decisions.md` 对照。

---

## 9. 上线检查清单（2026-12-25 目标）

### 9.1 必须（P0）

- [ ] 连续 **3 个交易日** 夜跑成功：影子文件日期、`signal_trade_date`、持仓非空抽检。
- [ ] 08:00 / 09:25 在**缺 shadow** 时明确失败且**不下单**（日志 + `output/morning/<日>.md` 可检索）。
- [ ] 模拟盘跑通：9:25 早盘提交 + **9:30 首拍** `morning_broker_check`；收盘后复盘核对成交；核对 xtquant 状态码表。
- [ ] Web 建议仅 **127.0.0.1** 监听（鉴权按产品决策可选）。
- [ ] `python -m pytest test/ -q` **0 failed**（flake 项已修）。
- [ ] `.env`：Mongo、QMT 桥、企微、LLM 密钥不入库；`.gitignore` 覆盖 `scheduler_state.json` / `runtime_state.json` / web job output。

### 9.2 强烈建议（P1）

- [ ] 夜跑与 Web 20:00 **仅单实例**（锁 + 勿重复启动 uvicorn 多进程各启调度器）。
- [ ] stockdb `数据更新.exe` 超时与告警接入盘前体检关键词。
- [ ] 跌停不买、涨停排队买：用 `limit_order_audit` JSONL 抽检一周。
- [ ] 制定「夜跑失败次日」人工 SOP：是否禁止 09:25 早盘、是否用手动 shadow 覆盖（当前设计为禁止在线重算下单）。

### 9.3 目标指标对齐

- 年化 10%、最大回撤 20% 为**产品目标**，需用 `backtester` + 影子账跟踪误差（`daily_trading_summary`）联合评估，非本次代码审查可证伪项。

---

## 10. 代码层问题（审查发现）

**2026-12-17 已修**：影子账实盘提交统一 `web/backend/job_scripts/_base.pipeline_for_shadow_live_submit`（`reconcile_after_execution=False`、`strategy=twap_buy`、批次间隔 0）；早盘与 `signal_service.execute_orders` 共用；`morning_0927` 按 `run(trade_date)` / 默认日与 **`shadow/{同日}.json`** 一致。

| # | 严重度 | 项 | 位置 |
|---|--------|-----|------|
| 1 | 高 | 无 API 鉴权；下单/触发夜跑/Mongo 任意查询（产品决策可不做） | `main.py` 路由全集 |
| 2 | ~~中~~ | ~~早盘 trade_date 与读 shadow 不一致~~ **已修** | `morning_0927.py` |
| 3 | 中 | 七任务 cron 与 `OrderSessionRunner`/`POST run_session` 行为重叠，勿双开 | `order_session.py` |
| 4 | 低 | 夜跑 `NightlyScheduler` 在主事件循环 await，长任务可能拖慢 API | `nightly_2000.py` |
| 5 | 低 | `_latest_shadow_snapshot` 等 legacy 辅助函数未再被任务调用 | `_base.py` |
| 6 | 低 | `get_daily_signals` / `validate_consistency` 无 HTTP 暴露（CLI/测为主） | `signal_service.py` |
| 7 | 低 | `job_persist` Mongo 日志截断 200 行 vs 内存 2000 行 | `job_persist.py` |

---

## 11. 改进建议（优先级排序）

1. **安全**：FastAPI 增加 API Key / 本地 only + 反代；`mongo_browser` 生产默认关闭或只读白名单集合。
2. **可观测性**：夜跑步骤 0 的 stockdb 结果写入结构化字段（不单靠日志文本）；Prometheus/健康检查端点（可选）。
3. **配置外置**：QMT 日志路径、stockdb 可配置化，减少 `D:\...` 硬编码。
4. **调度**：长期考虑单进程调度器 + 任务队列，避免 7 个 scheduler 同进程竞争线程池。
5. **测试**：固化 `test_job_scripts` help 用例；增加 `tail_1456` / `postmarket_1800` 与 shadow 缺失的契约测试（若尚未覆盖）。

---

## 12. 文件索引（审查抽样核心路径）

```
zstock/common/config/strategy_config.py
zstock/data_management/script/nightly_pipeline.py
zstock/data_management/script/nightly_pipeline_lock.py
zstock/strategy_management/pipeline.py
zstock/strategy_management/live_target.py
zstock/order_management/pipeline.py
zstock/order_management/broker.py
zstock/monitor_management/collectors.py
web/backend/main.py
web/backend/signal_service.py
web/backend/job_scripts/_base.py（`pipeline_for_shadow_live_submit`）
web/backend/job_scripts/{premarket_0800,morning_0927,intraday_0930,noon_1400,nightly_2000}.py
web/backend/routers/{orders,jobs,mongo_browser,data}.py
```

---

*本报告基于仓库当前工作区代码结构；未运行的全量 pytest 结果请在发布前本地执行并附在发布记录中。*
