-- A 股交易日历。数据来自 stockdb 在线表「交易日历」：
--   rd.get("交易日历", "2026").ol() → {"dates": ["2026-01-05", ...]}
-- trade_calendar 只存开市日；某年是否已同步完整，看 trade_calendar_years。
-- 年份未同步时，调用方不能把「表里没有这一天」当成休市。

CREATE TABLE IF NOT EXISTS trade_calendar (
    trade_date  date PRIMARY KEY,
    source      text NOT NULL DEFAULT 'stockdb',
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS trade_calendar_years (
    year        integer PRIMARY KEY,
    day_count   integer NOT NULL,
    source      text NOT NULL DEFAULT 'stockdb',
    synced_at   timestamptz NOT NULL DEFAULT now()
);
