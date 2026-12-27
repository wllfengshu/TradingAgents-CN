# Zstock 量化交易系统

灯控 + 波动率缩仓的三层 sleeve 组合策略：**截面选股（股票）** + **行业 ETF 轮动** + **低波防守（债/黄金）**。
红（防守 / 低波）→ 黄（限股票新开）→ 绿（进攻）；风险腿共用 `equity_scale.cap` 硬顶，详见 `zstock/docs/design_macro_regime_v2.md`。
具体规则、参数取值、回测口径详见下方三份文档，**它们是事实源**；本文件只做索引，不再重复策略细节。

## 事实源索引

| 文档 | 内容 | 什么时候去看 |
|---|---|---|
| [zstock/README.md](zstock/README.md) | 当前策略规则的完整描述，按 `strategy_params.json` 和代码写；"当前策略"列出灯、选股、行业 ETF、低波、风控及配置键 | 想知道**现在实际在跑**的规则是什么 |
| [zstock/common/config/strategy_params.json](zstock/common/config/strategy_params.json) | 唯一参数真源；所有阈值、窗口、仓位、ETF 池、因子权重都在这里 | 想**改参数**或确认某个数值 |
| [zstock/strategy_management/doc/README.md](zstock/strategy_management/doc/README.md) | 策略层架构：模块职责、信号契约、编排流程图 | 想**读代码**或新增一个模块 |
| [docs/decisions.md](docs/decisions.md) | 调参/重构/废弃的决策记录 | 想知道**某个参数或模块为什么变成现在这样** |

## 注意

- 本文件（`README.md`）历史上是一份过时的简化规则说明，存在多处与实现自相矛盾的数值（风格窗口、动量阈值、买入只数、股票仓位上限、止损开关）。2026-12-15 改写为索引，不再承载策略口径。
- 所有描述策略规则的代码级注释里，如果出现数值，**优先与 `strategy_params.json` 核对**。如果注释与配置冲突，以配置为准并在代码里修注释。
- `zstock/README.md` 里"当前策略"一节每一条规则都附带了对应的配置键名（如 `market_factors.trend_band`、`book_regime.equity_scale.cap`），顺着键名就能找到实际数值。

## 快速上手

```powershell
# 跑全量单测
E:\TradingAgents-CN\.venv\Scripts\python.exe -m pytest test -q --no-header

# 同步行情
E:\TradingAgents-CN\.venv\Scripts\python.exe -m zstock.data_management.script.sync_ohlcv --freq 1d

# 回测单个年份
E:\TradingAgents-CN\.venv\Scripts\python.exe -m zstock.strategy_management.script.run_night_backtests --suite night --only year_2025 --workers 3

# 七年回测
E:\TradingAgents-CN\.venv\Scripts\python.exe -m zstock.strategy_management.script.run_night_backtests --suite night --workers 3

# 启动 Web 控制台（默认仅本机访问；远程访问需配置 WEB_API_TOKEN，见下）
E:\TradingAgents-CN\.venv\Scripts\python.exe -m uvicorn web.backend.main:app --host 127.0.0.1 --port 18081 --reload
```

Web API 鉴权（`web/backend/auth.py`）：
- 未配置 `WEB_API_TOKEN`（默认）：只接受本机回环地址（`127.0.0.1` / `::1`）的请求，其它来源返回 403；
  `/api/health` 与 `OPTIONS` 预检免鉴权。
- 配置了 `WEB_API_TOKEN`（环境变量或项目根 `.env`）：请求必须带 `X-API-Token: <同值>`，否则 401；
  前端需以 `VITE_API_TOKEN=<同值>` 构建（`web/frontend/src/api.ts` 会自动附带该请求头）。
- 前端 Vite dev server 只监听 `127.0.0.1:5173` 并经代理访问 `127.0.0.1:18081`。

虚拟环境必须用 `E:\TradingAgents-CN\.venv\Scripts\python.exe`（系统 Python 缺 `fastapi`、`xtquant` 等依赖，回测/实盘都会失败）。

测试依赖单独放在 `requirements-dev.txt`（`-r requirements.txt` + `pytest`）；运行依赖（含 `psycopg[binary]`、`psycopg-pool`）见 `requirements.txt`。
