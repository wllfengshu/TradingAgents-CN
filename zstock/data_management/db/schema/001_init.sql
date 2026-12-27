-- zstock PostgreSQL schema v001（建表 + 主键/唯一约束；二级索引见 002_indexes.sql，导入完成后执行）
-- 设计依据：docs/pg_migration_plan.md 3.5 及 2026-12-27 实测数据形态。
-- 与计划书 3.5 草案的差异（按实测调整）：
--   1. ohlcv.trade_date 用 timestamp 而非 date：5m/1m 分钟线的 trade_date 带时分秒（"2026-11-30 09:35:00"），
--      日线存当日 00:00:00；这样日线/分钟线可用同一套区间比较（>= date, < date+1）。
--   2. ohlcv 原始字段 preClose / suspendFlag 落为 pre_close / suspend_flag（snake_case）。
--   3. 业务小表（orders/jobs/strategies/backtests/shadow_*）采用「常用列 + payload jsonb 全量原样」双存，
--      先保证数据无损与行为等价，后续仓储按需把字段提升为独立列。
--   4. 所有 code 列用 text 而非 char(6)：源数据存在 "DY600018"、"00001" 等非 6 位代码，
--      且 char(6) 会尾随补空格影响比较；统一按原值文本存储。
-- 幂等：全部 IF NOT EXISTS，可重复执行。

-- ---------------------------------------------------------------- 基础数据
CREATE TABLE IF NOT EXISTS stock_info (
    code         text PRIMARY KEY,
    name         text,
    is_mainboard boolean NOT NULL DEFAULT false,
    is_st        boolean NOT NULL DEFAULT false,
    list_date    date,
    delist_date  date,
    updated_at   timestamptz
);

CREATE TABLE IF NOT EXISTS sector (
    sector_code       text NOT NULL,
    source            text NOT NULL,
    sector_name       text,
    sector_type       text,
    sector_group      text,
    category          text,
    raw_key           text,
    stocks_updated_at timestamptz,
    updated_at        timestamptz,
    PRIMARY KEY (sector_code, source)
);

CREATE TABLE IF NOT EXISTS sector_members (
    sector_code text NOT NULL,
    source      text NOT NULL,
    code        text NOT NULL,
    PRIMARY KEY (sector_code, source, code),
    FOREIGN KEY (sector_code, source) REFERENCES sector (sector_code, source) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS lhb (
    code          text NOT NULL,
    trade_date    date NOT NULL,
    buy_value     double precision,
    sell_value    double precision,
    net_value     double precision,
    net_buy_ratio double precision,
    reasons       jsonb,
    updated_at    timestamptz,
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS fundamental_pershare (
    code         text NOT NULL,
    ann_date     date NOT NULL,
    bps          double precision,
    eps          double precision,
    roe          double precision,
    rev_growth   double precision,
    profit_growth double precision,
    debt_ratio   double precision,
    gross_margin double precision,
    PRIMARY KEY (code, ann_date)
);

CREATE TABLE IF NOT EXISTS fundamental_holder (
    id            bigserial PRIMARY KEY,
    code          text NOT NULL,
    ann_date      date,
    end_date      date,
    shareholder   double precision,
    shareholder_a double precision
);

-- ---------------------------------------------------------------- 因子（四类）
CREATE TABLE IF NOT EXISTS factor_market (
    trade_date date PRIMARY KEY,
    index_code text,
    index_name text,
    ma_window  integer,
    trend_gap  double precision
);

CREATE TABLE IF NOT EXISTS factor_sector (
    trade_date                 date NOT NULL,
    sector_code                text NOT NULL,
    sector_name                text,
    f21_rps_10d                double precision,
    f21_rps_20d                double precision,
    f21_rps_60d                double precision,
    f22_main_flow              double precision,
    f23_limit_up_density       double precision,
    f24_max_consecutive        double precision,
    f25_volume_slope_3d        double precision,
    f25_volume_slope_5d        double precision,
    f25_volume_slope_10d       double precision,
    f26_volume_growth_5d       double precision,
    f26_volume_growth_20d      double precision,
    f27_new_high_ratio         double precision,
    f28_consistency            double precision,
    f29_sector_breadth         double precision,
    f30_sector_concentration   double precision,
    f41_sector_turnover_crowding double precision,
    PRIMARY KEY (trade_date, sector_code)
);

CREATE TABLE IF NOT EXISTS factor_dragon (
    id                           bigserial PRIMARY KEY,
    trade_date                   date NOT NULL,
    code                         text NOT NULL,
    stock_name                   text,
    sector_code                  text,
    f31b_rps_percentile          double precision,
    f31_excess_return            double precision,
    f31_excess_return_5d         double precision,
    f31_excess_return_10d        double precision,
    f31_excess_return_15d        double precision,
    f31_excess_return_20d        double precision,
    f32_amount                   double precision,
    f33_consecutive_boards       double precision,
    f34_resonance_pct            double precision,
    f34_resonance_pct_3d         double precision,
    f34_resonance_pct_5d         double precision,
    f34_resonance_pct_10d        double precision,
    f35_bollinger_trend          double precision,
    f35_bollinger_pass           double precision,
    f36_identity_premium         double precision,
    f37_relative_strength        double precision,
    f38_turnover_anomaly         double precision,
    f39_pb                       double precision,
    f40_holder_change            double precision,
    f42_drawdown_resilience      double precision,
    lottery_upl                  double precision,
    imax_20d                     double precision,
    breakout_rate                double precision,
    peer_avg_f42                 double precision,
    peer_dev_f42                 double precision,
    -- 按 (trade_date, sector_code, code) 覆盖写（upsert）；
    -- PG 用同一组列做唯一键，factor_store.upsert_factor_dragon_rows 依赖它。
    CONSTRAINT factor_dragon_key UNIQUE (trade_date, sector_code, code)
);

CREATE TABLE IF NOT EXISTS factor_force (
    trade_date                    date NOT NULL,
    code                          text NOT NULL,
    stock_name                    text,
    sector_code                   text,
    fcoop1_main_net_ratio         double precision,
    fcoop2_main_retail_ratio      double precision,
    fcoop3_sustained_days         double precision,
    fcoop3_sustained_days_3d      double precision,
    fcoop3_sustained_days_5d      double precision,
    fcoop3_sustained_days_10d     double precision,
    fcoop4_turnover_quality       double precision,
    fcoop5_main_flow_acceleration double precision,
    fcoop6_main_force_aggression  double precision,
    fcoop7_super_large_net_ratio  double precision,
    fcoop8_main_flow_trend_5d     double precision,
    dragon_consistency_5d         double precision,
    f_power_divergence            double precision,
    f_main_force_persistence      double precision,
    f_mean_reversion_signal       double precision,
    longhu_board_bonus            double precision,
    PRIMARY KEY (trade_date, code)
);

-- ---------------------------------------------------------------- 行情（按月分区）
CREATE TABLE IF NOT EXISTS ohlcv (
    code         text NOT NULL,
    trade_date   timestamp NOT NULL,
    period       text NOT NULL,
    open         double precision,
    high         double precision,
    low          double precision,
    close        double precision,
    pre_close    double precision,
    volume       double precision,
    amount       double precision,
    pct_chg      double precision,
    turnover_rate double precision,
    turnover     double precision,
    amplitude    double precision,
    float_share  double precision,
    suspend_flag integer,
    name         text,
    PRIMARY KEY (code, trade_date, period)
) PARTITION BY RANGE (trade_date);

DO $$
DECLARE
    d date := date '2000-01-01';
BEGIN
    WHILE d < date '2027-01-01' LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS ohlcv_%s PARTITION OF ohlcv FOR VALUES FROM (%L) TO (%L)',
            to_char(d, 'YYYYMM'), d::timestamp, (d + interval '1 month')::timestamp
        );
        d := (d + interval '1 month')::date;
    END LOOP;
    EXECUTE 'CREATE TABLE IF NOT EXISTS ohlcv_default PARTITION OF ohlcv DEFAULT';
END $$;

-- ---------------------------------------------------------------- 资金流（按月分区）
CREATE TABLE IF NOT EXISTS capital_flow (
    code            text NOT NULL,
    trade_date      date NOT NULL,
    period          text NOT NULL,
    name            text,
    open            double precision,
    high            double precision,
    low             double precision,
    close           double precision,
    volume          double precision,
    turnover        double precision,
    main_net        double precision,
    rsi1            double precision,
    rsi2            double precision,
    rsi3            double precision,
    l_buy_amount    double precision,
    l_buy_volume    double precision,
    l_net           double precision,
    l_sell_amount   double precision,
    l_sell_volume   double precision,
    m_buy_amount    double precision,
    m_buy_volume    double precision,
    m_net           double precision,
    m_sell_amount   double precision,
    m_sell_volume   double precision,
    s_buy_amount    double precision,
    s_buy_volume    double precision,
    s_net           double precision,
    s_sell_amount   double precision,
    s_sell_volume   double precision,
    xl_buy_amount   double precision,
    xl_buy_volume   double precision,
    xl_net          double precision,
    xl_sell_amount  double precision,
    xl_sell_volume  double precision,
    main_net_ratio  double precision,
    main_net_pct    double precision,
    xl_net_ratio    double precision,
    xl_net_pct      double precision,
    updated_at      timestamptz,
    PRIMARY KEY (code, trade_date, period)
) PARTITION BY RANGE (trade_date);

DO $$
DECLARE
    d date := date '2020-01-01';
BEGIN
    WHILE d < date '2027-01-01' LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS capital_flow_%s PARTITION OF capital_flow FOR VALUES FROM (%L) TO (%L)',
            to_char(d, 'YYYYMM'), d::date, (d + interval '1 month')::date
        );
        d := (d + interval '1 month')::date;
    END LOOP;
    EXECUTE 'CREATE TABLE IF NOT EXISTS capital_flow_default PARTITION OF capital_flow DEFAULT';
END $$;

-- ---------------------------------------------------------------- 业务状态（常用列 + payload jsonb 全量）
CREATE TABLE IF NOT EXISTS orders (
    order_id            text PRIMARY KEY,
    status              text,
    stock_code          text,
    trade_date          date,
    created_at          timestamptz,
    updated_at          timestamptz,
    commissions         jsonb,
    fills               jsonb,
    payload             jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS strategies (
    id          text PRIMARY KEY,
    name        text,
    description text,
    params      jsonb,
    created_at  timestamptz,
    updated_at  timestamptz,
    payload     jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS backtests (
    id          text PRIMARY KEY,
    strategy_id text,
    job_id      text,
    status      text,
    start_date  date,
    end_date    date,
    metrics     jsonb,
    equity      jsonb,
    error       text,
    created_at  timestamptz,
    finished_at timestamptz,
    payload     jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id          text PRIMARY KEY,
    kind        text,
    status      text,
    message     text,
    params      jsonb,
    result      jsonb,
    logs        jsonb,
    created_at  timestamptz,
    updated_at  timestamptz,
    finished_at timestamptz,
    payload     jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow_snapshots (
    trade_date        date PRIMARY KEY,
    signal_trade_date date,
    market_grade      text,
    book_state        text,
    regime            text,
    volatility_regime text,
    holdings          jsonb,
    payload           jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow_receipts (
    snapshot_date   date PRIMARY KEY,
    execution_date  date,
    executed_at     text,
    status          text,
    orders_submitted integer,
    by_code         jsonb,
    payload         jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_reconciliation (
    trade_date date PRIMARY KEY,
    status     text,
    generated_at text,
    payload    jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS factor_evals (
    id         bigserial PRIMARY KEY,
    job_id     text,
    layer      text,
    field      text,
    created_at timestamptz,
    payload    jsonb NOT NULL
);
