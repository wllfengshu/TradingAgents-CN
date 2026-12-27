-- zstock PostgreSQL 二级索引（数据导入之后执行；见 001_init.sql）
-- 二级索引：覆盖门面查询的过滤/排序路径（主键与唯一键已由 001 的约束提供）。

-- 行情：code+period+date 区间、period+date 全市场扫描
CREATE INDEX IF NOT EXISTS ohlcv_code_period_date ON ohlcv (code, period, trade_date);
CREATE INDEX IF NOT EXISTS ohlcv_period_date ON ohlcv (period, trade_date);

-- 资金流：code+period+date 区间、date+period 按日扫描
CREATE INDEX IF NOT EXISTS capital_flow_code_period_date ON capital_flow (code, period, trade_date);
CREATE INDEX IF NOT EXISTS capital_flow_date_period ON capital_flow (trade_date, period);

-- 因子：按日面板 / 个股回查
CREATE INDEX IF NOT EXISTS factor_sector_sector_date ON factor_sector (sector_code, trade_date);
-- (trade_date, sector_code, code) 已由 001_init.sql 的 factor_dragon_key 唯一约束覆盖
CREATE INDEX IF NOT EXISTS factor_dragon_code_date ON factor_dragon (code, trade_date);
CREATE INDEX IF NOT EXISTS factor_force_code_date ON factor_force (code, trade_date);

CREATE INDEX IF NOT EXISTS stock_info_mainboard_st ON stock_info (is_mainboard, is_st);
CREATE INDEX IF NOT EXISTS sector_source_sector ON sector (source, sector_code);

CREATE INDEX IF NOT EXISTS lhb_date_desc ON lhb (trade_date DESC);

CREATE INDEX IF NOT EXISTS fundamental_holder_code_ann ON fundamental_holder (code, ann_date);
CREATE INDEX IF NOT EXISTS fundamental_holder_code_end ON fundamental_holder (code, end_date);

-- 业务表：按状态/时间/外键的常用检索
CREATE INDEX IF NOT EXISTS orders_status ON orders (status);
CREATE INDEX IF NOT EXISTS strategies_name ON strategies (name);
CREATE INDEX IF NOT EXISTS strategies_updated_at ON strategies (updated_at DESC);
CREATE INDEX IF NOT EXISTS backtests_strategy_created ON backtests (strategy_id, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_created_at ON jobs (created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status);
CREATE INDEX IF NOT EXISTS jobs_kind_trigger_created ON jobs (kind, (params ->> 'trigger'), created_at DESC);
CREATE INDEX IF NOT EXISTS factor_evals_created_at ON factor_evals (created_at DESC);
CREATE INDEX IF NOT EXISTS factor_evals_job_id ON factor_evals (job_id);
CREATE INDEX IF NOT EXISTS factor_evals_layer_field_created ON factor_evals (layer, field, created_at DESC);
