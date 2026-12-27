-- 004：capital_flow 补 4 个派生占比列 + stock_info 补上市/退市日期列（已存在库升级用）
--
-- 背景 1：sync_capital_flow._frames_to_df 在合并 turnover 后计算
--   main_net_ratio / main_net_pct / xl_net_ratio / xl_net_pct 四个占比字段
--   （旧 Mongo 文档里就带这四个字段），001 初版漏建列导致仓储层写入时静默丢弃。
--   这里补列，market_store.upsert_capital_flow_records 同步写入。
--
-- 背景 2：query_service.get_all_stocks(as_of) / prefilters / backtester 等仍按
--   list_date / delist_date 做上市/退市截断，但 001 的 stock_info 没有这两列。
--   补可空列（当前无权威数据源，先建列占位；as-of 过滤仍以「当日有 OHLCV」交集兜底）。

ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS main_net_ratio double precision;
ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS main_net_pct   double precision;
ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS xl_net_ratio   double precision;
ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS xl_net_pct     double precision;

ALTER TABLE stock_info ADD COLUMN IF NOT EXISTS list_date   date;
ALTER TABLE stock_info ADD COLUMN IF NOT EXISTS delist_date date;
