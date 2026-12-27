-- 003：factor_dragon 对齐 precompute_factors 的写入字段，并补唯一键（已存在库升级用）
--
-- 背景：001_init.sql 初版只建到 f40_holder_change，但 precompute_factors._store_dragon
-- 还写 P3/P4 的 6 个字段（f42_drawdown_resilience / lottery_upl / imax_20d /
-- breakout_rate / peer_avg_f42 / peer_dev_f42，仅计算存库、未接入打分）。
-- 历史数据迁移时因表缺这些列未写入，这里补列（历史值已于 2026-12-27 回填，2023-01-03 起才有）。
--
-- 同时把按 (trade_date, sector_code, code) 覆盖写语义落到唯一键上，
-- 供 factor_store.upsert_factor_dragon_rows 的 ON CONFLICT 使用。

ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS f42_drawdown_resilience double precision;
ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS lottery_upl             double precision;
ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS imax_20d                double precision;
ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS breakout_rate           double precision;
ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS peer_avg_f42            double precision;
ALTER TABLE factor_dragon ADD COLUMN IF NOT EXISTS peer_dev_f42            double precision;

DROP INDEX IF EXISTS factor_dragon_date_sector_code;
CREATE UNIQUE INDEX IF NOT EXISTS factor_dragon_key
    ON factor_dragon (trade_date, sector_code, code);
