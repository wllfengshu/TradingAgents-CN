"""域仓储（PostgreSQL 实现）。

约定：
- 每个模块 = 一个业务域；同步函数是实现本体（纯 SQL，线程安全，任何线程可直接调），
  同名 async 版本由 ``db.connection.run_sync`` 丢到工作线程执行（不阻塞事件循环）。
- 出参一律是历史文档形态的 dict（日期字符串、naive UTC 的 updated_at、NaN→None），
  让 ``query_service`` 门面与上层调用方零改动。
- 入参是基础类型/dict；日期 ``YYYY-MM-DD``、代码为规范 6 位字符串（门面先归一）。
- 错误只抛 ``db.errors`` 里的域错误；"出错返回 False/{} /[]" 这类业务兜底在
  兼容层（``data_management/shadow_store.py`` 等）或路由里做。

模块地图：
    market_store   行情/资金流/龙虎榜/股票元数据/板块/基本面（读）
    factor_store   四类因子（读）
    shadow_store   影子账快照与调仓回执
    strategy_store 策略与回测记录
    job_store      任务与因子评估记录
    order_store    委托单台账
    recon_store    每日对账
    calendar_store 交易日历（开市日与已同步年份）
    system_store   连通性探测、表/列清单（数据浏览）
"""
