"""
ZStock Web API

启动（项目根目录）:
    .\\.venv\\Scripts\\python.exe -m uvicorn web.backend.main:app --host 127.0.0.1 --port 18081
"""
from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.logging_setup import setup_logging

# 实盘入口：配置 root logger 落盘到 logs/web_backend/<YYYY-MM-DD>.log
# （与其他脚本同一口径：每脚本一个文件夹、每天一个文件；常驻进程跨午夜由
# _DayRollingFileHandler 自动切到新日期文件，同一天反复启动追加写）。
# 这里配置的是 root logger，同进程内 order_management/strategy_management 等模块的
# logging.getLogger(__name__) 调用都会继承这个 handler，不用在每个模块里单独配置。
setup_logging(
    "web_backend",
    file_fmt="%(asctime)s  %(levelname)-7s  %(name)s: %(message)s",
    console_fmt="%(asctime)s  %(levelname)-7s  %(name)s: %(message)s",
)

from web.backend.routers import (
    backtests,
    data,
    factors,
    jobs,
    monitor,
    mongo_browser,
    orders,
    performance,
    reconciliation,
    shadow,
    sources,
    strategies,
    workbench,
)


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        from zstock.common.utils import db_utils as db_module

        await db_module.db_manager.init_mongodb()
        from zstock.data_management.strategy_store import ensure_strategy_indexes

        await ensure_strategy_indexes(db_module.db_manager.mongo_db)
        from web.backend.daily_reconciliation import ensure_daily_reconciliation_indexes

        await ensure_daily_reconciliation_indexes(db_module.db_manager.mongo_db)
        # 上次进程被杀时，隔离任务不会走 finally，Mongo 里会永久 running
        from web.backend import job_persist

        await job_persist.ensure_job_indexes()
        reaped = await job_persist.reap_orphan_jobs()
        if reaped.get("updated"):
            logger.error("启动清理幽灵任务 %s", reaped)
    except Exception as e:
        # 允许 API 启动；具体接口在缺库时返回 503
        logger.error("Mongo 初始化跳过/失败: %s", e)
    # 4 个定时调度 + 3 个调试 CLI（web.backend.job_scripts）：
    # 08:00 盘前 / 09:15~14:59 盘中（含 9:15 集合竞价报单 + 14:00 撤挂 + 14:55~14:59 盘尾避险窗口）/
    # 18:00 复盘 / 20:00 夜跑；早盘集合竞价/午盘撤挂/盘尾避险保留 CLI，生产并入盘中任务。
    try:
        # 调度器构造/_load 会在主事件循环里同步算 next_run（只读交易日历内存缓存）。
        # 首次预热放到 worker 线程，避免启动阶段在主循环里同步访问 akshare。
        from web.backend.job_scripts._base import warm_trading_calendar

        await asyncio.wait_for(warm_trading_calendar(force=True), timeout=10.0)
    except Exception as e:
        logger.warning("预热交易日历失败（调度退化为只跳周末）: %s", e)
    try:
        from web.backend.job_scripts import ALL_SCHEDULERS

        for _key, _sched in ALL_SCHEDULERS.items():
            _sched.start()
            logger.info("Python 定时任务调度已启动 [%s] %s", _key, _sched.status())
    except Exception as e:
        logger.error("定时任务调度启动失败: %s", e)
    yield
    try:
        from web.backend.job_scripts import ALL_SCHEDULERS

        for _key, _sched in ALL_SCHEDULERS.items():
            try:
                await _sched.stop()
            except Exception as e:
                logger.warning("停止调度 [%s] 失败（继续收口其余调度）: %s", _key, e)
    except Exception as e:
        logger.warning("停止定时调度时忽略异常: %s", e)
    try:
        from zstock.common.utils import db_utils as db_module

        await db_module.db_manager.close_connections()
    except Exception as e:
        logger.warning("关闭 MongoDB 连接时忽略异常: %s", e)


app = FastAPI(title="ZStock Web API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(jobs.router)
app.include_router(data.router)
app.include_router(factors.router)
app.include_router(strategies.router)
app.include_router(backtests.router)
app.include_router(orders.router)
app.include_router(performance.router)
app.include_router(reconciliation.router)
app.include_router(shadow.router)
app.include_router(workbench.router)
app.include_router(sources.router)
app.include_router(mongo_browser.router)
app.include_router(monitor.router)


@app.get("/api/health")
async def health():
    return {"ok": True, "service": "zstock-web"}
