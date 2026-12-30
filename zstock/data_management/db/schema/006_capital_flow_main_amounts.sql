-- 主力（大单+超大单）买入/卖出额，万元；stockdb 只给合计值 main_in/main_out，不分档。
-- fcoop6 主力进攻强度 = main_buy_amount / main_sell_amount。
ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS main_buy_amount  double precision;
ALTER TABLE capital_flow ADD COLUMN IF NOT EXISTS main_sell_amount double precision;
