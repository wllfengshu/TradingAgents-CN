# ZStock Web 控制台

React + Vite + **Ant Design** 前端，FastAPI 后端。策略 / 回测 / 订单 / 任务落 **PostgreSQL**；行情同步走 **stockdb → PostgreSQL**。

> 访问控制：Web API 默认只接受本机回环（`127.0.0.1` / `::1`）访问；配置 `WEB_API_TOKEN`
> 后所有请求须带 `X-API-Token: <同值>`（前端构建注入 `VITE_API_TOKEN`）。详见根 `README.md`。

## 启动

在项目根目录：

```powershell
# 1) 后端 API（示例端口 18081，与 frontend/vite.config.ts 代理一致）
.\.venv\Scripts\python.exe -m uvicorn web.backend.main:app --host 127.0.0.1 --port 18081

# 2) 前端 :5173
cd .\web\frontend\;npm run dev
```

浏览器：http://127.0.0.1:5173  

## 功能

| 导航 | 说明 |
|------|------|
| 工作台 | 今日状态、行情、快捷入口 |
| 研究 | 因子库（按层浏览，无动量/反转分栏）/ 策略库 / 回测 |
| 运维 | 数据源探测 · 数据库只读浏览（PostgreSQL 表） · 任务与夜跑（Python 调度） |
| 交易 | 订单只读 |

7 个定时任务（盘前体检 / 早盘 / 盘中 / 午盘 / 盘尾 / 盘后复盘 / 夜间计算）
统一在 API 进程内由 `web/backend/job_scripts/` 调度，随 `main.py` 的 lifespan
启动/停止；默认时间见 `zstock/common/config/strategy_params.json` 的
`trading_schedule`，实际生效时间以各任务 `scheduler_state.json` 为准。

不要再用旧的 `zstock.{data_management,monitor_management}.script.*_scheduler`
启动常驻进程：它们与新调度器读写同一份 state，会双触发并互相覆盖状态
（旧 CLI 现在只打印弃用提示）。手工补跑 / 改时间 / 禁用可用对应 job 脚本：

```powershell
.\.venv\Scripts\python.exe -m web.backend.job_scripts.nightly_2000 --run-once
.\.venv\Scripts\python.exe -m web.backend.job_scripts.nightly_2000 --time 20:00
.\.venv\Scripts\python.exe -m web.backend.job_scripts.premarket_0800 --disable
```

## PostgreSQL 表（Web）

- `strategies` / `backtests` / `orders`
