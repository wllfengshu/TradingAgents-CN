-- 日线等比前复权因子：入库价 = 原始价 × adj_factor（最新一根为 1）。
-- NULL 表示 2026-12-27 之前写入的旧口径行（等差复权/接口错误复权），需重建。
ALTER TABLE ohlcv ADD COLUMN IF NOT EXISTS adj_factor double precision;
