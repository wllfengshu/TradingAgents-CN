# monitor_management

盘前体检：每天开盘前自动跑一次，把"昨晚算出来的调仓目标""系统运行日志""国内外
财经快讯"打包喂给 LLM，让它判断今天开盘前有没有值得人看一眼的问题，达到阈值
才发企业微信告警。不管 AI/企微能不能用，本地报告每次都会写一份。

## 模块

- `../collectors.py` — 收集三类原始数据，拿不到就返回带 `error` 字段的结构，不抛异常：
  - `collect_target_positions()`：读最新的影子账快照（`../../strategy_management/script/output/shadow`），带"是不是新鲜数据"的判断
  - `collect_system_health()`：夜跑调度状态 + 最近 N 小时 nightly/web_backend/QMT 桥的报错日志
  - `collect_news()`：akshare 东方财富全球财经快讯（免费、不用 key，国内外都有）
- `../llm_client.py` — 调阿里百炼（DashScope，OpenAI 兼容接口）分析，要求模型回
  固定结构 JSON（`risk_level`/`summary`/`issues`/`recommendation`）。没配
  `DASHSCOPE_API_KEY` 或调用失败都抛 `LLMUnavailable`，调用方应该捕获并跳过
  这一步，而不是让整个脚本崩掉。
- `../wecom_sender.py` — 企业微信群机器人 webhook，发 markdown 消息，超长自动分片。
  没配 `WECOM_WEBHOOK_URL` 或发送失败都抛 `WeComUnavailable`。
- `../script/premarket_review.py` — 主流程：收集数据 → 拼 prompt → 调 LLM → 按
  `risk_alert_threshold` 决定要不要发企微 → 本地报告（`script/output/premarket/
  <date>.md` 和 `.json`）每次都写。
- `../script/premarket_scheduler.py` — 进程内定时调度，和 `nightly_scheduler.py`
  是同一个模式（单例、asyncio 轮询、状态落盘到 `script/output/scheduler_state.json`）。
  随 `web/backend/main.py` 的 FastAPI lifespan 一起启动。

## 配置

- `../../common/config/strategy_params.json` 的 `premarket_review` 块：
  `risk_alert_threshold`（none/low/medium/high，默认 medium）、`news_limit`、
  `log_lookback_hours`、`schedule_time`（默认 08:30，早于 09:15 开盘集合竞价）。
- `../../../.env` 里的 `DASHSCOPE_API_KEY`/`DASHSCOPE_URL`/`DASHSCOPE_MODEL`（AI 分析）
  和 `WECOM_WEBHOOK_URL`（企微推送）。两个都没配时，脚本仍能跑完、写出本地
  报告，只是会在报告里写清楚"AI 分析跳过"/"未推送企微"，不是 bug。

## 运行

```
python -m zstock.monitor_management.script.premarket_review          # 跑一次完整流程
python -m zstock.monitor_management.script.premarket_review --no-llm # 只收集数据，不调 AI
python -m zstock.monitor_management.script.premarket_review --no-push # 不发企微，只写本地报告
python -m web.backend.job_scripts.premarket_0800 --run-once
python -m web.backend.job_scripts.premarket_0800 --time 08:30
```

不用操作系统的定时任务——调度跑在 Web 后端进程内（随 `../../../web/backend/main.py` 的
FastAPI lifespan 启动 `web.backend.job_scripts` 的 7 个调度单例），所以要让 08:30 的
自动体检生效，后端进程必须在跑；后端重启后调度会自动重新启动。旧的
`script/premarket_scheduler.py` / `script/nightly_scheduler.py` CLI 已废弃（与新
调度器共用 state 会双触发），不要再单独启动常驻进程。

Web 端：`GET/POST /api/jobs/scheduler/premarket`（和 `/scheduler/nightly` 同构）。

## 测试

`../../../test/zstock/monitor_management` 覆盖每个 collector 的正常/缺失路径、LLM 客户端
的"没 key/HTTP 失败/JSON 不合法"路径、企微发送的分片切分正确性、以及主流程
按 `risk_level` 阈值决定是否推送的逻辑。

## 已知的后续方向（未实现）

一开始的占位笔记提到想接的数据源：政策数据、两融余额、美联储利率、CPI 这类
宏观指标。现在只有"调仓目标 + 系统日志 + 财经快讯"三块，要加新数据源往
`../collectors.py` 加一个 `collect_*` 函数、在 `build_prompt()` 里拼进去即可，
不需要改调用链路。
