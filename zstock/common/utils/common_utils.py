# =========================== 通用常量 ===========================

# 资金流单位换算：xtquant L2 净额字段(main_net/m_net/s_net)单位为"万元"，
# 成交额字段(turnover)单位为"元"。统一换算到元，保证净值比量纲一致。
WAN_TO_YUAN = 10000.0

# =========================== 通用工具 ===========================

import math
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Optional

import numpy as np

try:
    from zoneinfo import ZoneInfo as _ZoneInfo
except Exception:  # pragma: no cover - 老解释器兜底
    _ZoneInfo = None

# 全项目订单/委托/成交时间统一为上海时间（Asia/Shanghai，UTC+8）。
# 2026-12-18 之前落库的是 UTC ISO（+00:00），前端靠浏览器本地时区补 8 小时，
# 一旦浏览器不在东八区就显示错。现在统一写带 +08:00 偏移的 ISO，
# 字符串前 10 位就是上海自然日，日期筛选/今日判断直接按前缀比较即可。
_SHANGHAI_TZ = _ZoneInfo("Asia/Shanghai") if _ZoneInfo else timezone(timedelta(hours=8))


def shanghai_now_iso() -> str:
    """当前上海时间的 ISO8601（带 +08:00 偏移），[:10] 即上海自然日。"""
    return datetime.now(_SHANGHAI_TZ).isoformat()


def to_shanghai_iso(value, *, fallback_original: bool = True):
    """把任意时间口径统一成上海 ISO8601；无法解析时保留原值或回退当前时间。

    - 带偏移的 ISO 串：换算到上海（历史 UTC 数据也能安全读出上海时间）
    - 不带偏移的 ISO / "YYYY-MM-DD HH:MM:SS"：视为上海本地时间
    - epoch 秒 / 毫秒数值：按上海时区还原
    - 其它脏值：原样返回（不凭空造时间），fallback_original=False 时给当前时间
    """
    if value is None or value == "":
        return shanghai_now_iso() if not fallback_original else ""
    raw = value
    if isinstance(raw, (int, float)):
        try:
            ts = float(raw)
            if ts >= 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, _SHANGHAI_TZ).isoformat()
        except (OverflowError, OSError, ValueError):
            return str(raw) if fallback_original else shanghai_now_iso()
    text = str(raw).strip()
    if not text:
        return shanghai_now_iso() if not fallback_original else ""
    if text.isdigit() and len(text) >= 12:
        try:
            ts = float(text)
            if ts >= 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, _SHANGHAI_TZ).isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text if fallback_original else shanghai_now_iso()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SHANGHAI_TZ)
    return dt.astimezone(_SHANGHAI_TZ).isoformat()


@lru_cache(maxsize=65536)
def _normalize_code_cached(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if '.' in normalized:
        normalized = normalized.split('.', 1)[0]
    for prefix in ('SH', 'SZ', 'BJ'):
        if normalized.startswith(prefix):
            return normalized[len(prefix):]
    return normalized


def normalize_code(symbol: str) -> str:
    """规范化股票代码为 6 位纯数字（去除 SH/SZ/BJ 前后缀和 .SH/.SZ 等后缀）。"""
    if type(symbol) is str:
        return _normalize_code_cached(symbol)
    normalized = (symbol or '').strip().upper()
    if '.' in normalized:
        normalized = normalized.split('.', 1)[0]
    for prefix in ('SH', 'SZ', 'BJ'):
        if normalized.startswith(prefix):
            return normalized[len(prefix):]
    return normalized

@lru_cache(maxsize=16384)
def _normalize_date_cached(date_str: str) -> str:
    s = date_str.replace("-", "").replace("/", "").strip()[:8]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return date_str


def normalize_date(date_str: str) -> str:
    """统一为存储与查询用的日期格式：YYYY-MM-DD。

    接受 YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD。
    """
    if type(date_str) is str:
        return _normalize_date_cached(date_str)
    s = (date_str or "").replace("-", "").replace("/", "").strip()[:8]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return date_str

def to_yyyymmdd(date_str: str) -> str:
    """转为外部 API 常用的紧凑日期 YYYYMMDD（不用于库内落库）。"""
    return (date_str or "").replace("-", "").replace("/", "").strip()[:8]

def is_main_board(code: str) -> bool:
    """根据代码前缀判断是否主板（排除科创板688/创业板300-301/北交所8xx）。"""
    code = str(code).strip()
    if not code or len(code) < 3:
        return False
    if code.startswith('688'):
        return False
    if code.startswith(('300', '301')):
        return False
    if len(code) == 6 and code.startswith('8'):
        return False
    return code.startswith(
        ("600", "601", "602", "603", "605", "000", "001", "002", "003")
    )

def is_st(name: str) -> bool:
    """根据股票名称判断是否 ST（含 *ST / ST）。"""
    return 'ST' in (name or '').upper()

# 创业板注册制涨跌幅由 10% 改为 20% 的生效日（含当日）。
_CHINEXT_20_DATE = "2020-08-24"


@lru_cache(maxsize=131072)
def _limit_ratio_cached(code: str, trade_date, name: str) -> float:
    c = normalize_code(code)
    st = is_st(name)
    if c.startswith("688"):
        return 0.20
    if c.startswith(("300", "301")):
        if trade_date and normalize_date(trade_date) < _CHINEXT_20_DATE:
            return 0.05 if st else 0.10
        return 0.20
    if len(c) == 6 and (c.startswith(("8", "4")) or c.startswith("92")):
        return 0.30
    if st:
        return 0.05
    return 0.10


def limit_ratio(code: str, trade_date: Optional[str] = None, name: str = "") -> float:
    """法定涨跌幅比例。

    主板 10%，主板 ST/*ST 5%，科创板 20%，北交所 30%。
    创业板在 2020-08-24 之前为 10%（ST 5%），当日及之后为 20%。
    """
    if type(code) is str and (trade_date is None or type(trade_date) is str) and type(name) is str:
        return _limit_ratio_cached(code, trade_date, name)
    c = normalize_code(code)
    st = is_st(name)
    if c.startswith("688"):
        return 0.20
    if c.startswith(("300", "301")):
        if trade_date and normalize_date(str(trade_date)) < _CHINEXT_20_DATE:
            return 0.05 if st else 0.10
        return 0.20
    if len(c) == 6 and (c.startswith(("8", "4")) or c.startswith("92")):
        return 0.30
    if st:
        return 0.05
    return 0.10


def limit_up_threshold(code: str, trade_date: Optional[str] = None, name: str = "") -> float:
    """法定涨跌幅比例。成交判定用 is_limit_up / is_limit_down（四舍五入到分）。"""
    return limit_ratio(code, trade_date, name)


@lru_cache(maxsize=16384)
def _price_tick_cached(code: str) -> float:
    c = normalize_code(code)
    if c.startswith(("5", "1")):
        return 0.001
    return 0.01


def price_tick(code: str) -> float:
    """最小申报价格变动单位：ETF/LOF/债基等基金及债券 0.001，股票 0.01。

    2026-12-21 修复：此前 limit_price 一律 round(..., 2)，ETF 的 0.001 价位
    被抹掉（511090 前收 123.96 的 10% 跌停价应 111.564，旧逻辑算成 111.56，
    低于真实跌停价 0.004，宽价报单/裁剪都会被交易所拒单或失效）。
    """
    if type(code) is str:
        return _price_tick_cached(code)
    c = normalize_code(code)
    if c.startswith(("5", "1")):
        return 0.001
    return 0.01


def limit_price(
    pre_close: float, ratio: float, *, up: bool, code: Optional[str] = None
) -> float:
    """涨跌停价：前收 × (1±比例)，按该证券最小变动单位四舍五入（半入）。

    code 传入时按品种取 tick（ETF 0.001 / 股票 0.01）；不传保持旧口径 0.01
    以兼容既有调用方与测试。
    """
    try:
        pre = float(pre_close)
        r = float(ratio)
    except (TypeError, ValueError):
        return float("nan")
    if not (pre > 0) or not math.isfinite(pre) or not math.isfinite(r):
        return float("nan")
    raw = pre * (1.0 + r if up else 1.0 - r)
    tick = price_tick(code) if code else 0.01
    try:
        # 快路径：先用 float 算步数，只有恰好落在半步边界附近（|frac-0.5|<=1e-7，
        # 实际几乎不出现）才退回 Decimal(str(raw)) 的 ROUND_HALF_UP 精确语义。
        # 结果与原来的纯 Decimal 实现逐位一致：整数步长 / 100（或 / 1000）就是
        # Decimal(steps * tick) 转 float 的最近双精度值（0.01/0.001 已验证）。
        x = raw / tick
        fx = math.floor(x)
        frac = x - fx
        if 0.5 - 1e-7 <= frac <= 0.5 + 1e-7:
            from decimal import Decimal, ROUND_HALF_UP

            raw_d = Decimal(str(raw))
            tick_d = Decimal(str(tick))
            steps_d = (raw_d / tick_d).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            return float(steps_d * tick_d)
        steps = fx + 1.0 if frac > 0.5 else fx
        if tick == 0.01:
            return steps / 100.0
        if tick == 0.001:
            return steps / 1000.0
        return float(steps) * tick
    except Exception:
        decimals = 3 if tick < 0.01 else 2
        return round(raw + 1e-8, decimals)



def limit_ratio_needs_dates(code: str) -> bool:
    """该代码的法定涨跌幅是否依赖交易日（仅创业板 300/301 在 2020-08-24 前后不同）。"""
    return normalize_code(code).startswith(("300", "301"))


def limit_price_vec(code: str, pre_close, trade_dates=None, *, up: bool = True) -> np.ndarray:
    """`limit_price` 的向量化版本：对一段前收/日期逐元素给出同一涨跌停价（逐位一致）。

    仅用于批量判定「涨停/跌停/炸板」等逐日计数场景，语义与逐元素调用
    ``limit_price(pre, limit_ratio(code, date), up=up, code=code)`` 相同：
    - 常规位置用 float 计算步数后 /100（/1000），与 Decimal(steps*tick) 转 float 一致；
    - 落在半步边界（|frac-0.5|<=1e-7）或异常值才回退到标量 `limit_price`。
    """
    pre = np.asarray(pre_close, dtype=float)
    tick = price_tick(code)
    if limit_ratio_needs_dates(code):
        if trade_dates is None:
            ratios = np.full(pre.shape, 0.20, dtype=float)
        else:
            dates_arr = np.array(
                [
                    normalize_date(str(d)) if d is not None and str(d) != "" else "9999-99-99"
                    for d in trade_dates
                ],
                dtype=object,
            )
            ratios = np.where(dates_arr < _CHINEXT_20_DATE, 0.10, 0.20).astype(float)
    else:
        ratios = float(limit_ratio(code, None, ""))
    raw = pre * (1.0 + ratios if up else 1.0 - ratios)
    with np.errstate(invalid="ignore", over="ignore"):
        x = raw / tick
        fx = np.floor(x)
        frac = x - fx
        steps = np.where(frac > 0.5, fx + 1.0, fx)
        if tick == 0.01:
            vals = steps / 100.0
        elif tick == 0.001:
            vals = steps / 1000.0
        else:
            vals = steps * tick
        ok = (pre > 0) & np.isfinite(pre) & np.isfinite(raw) & np.isfinite(steps)
        out = np.where(ok, vals, np.nan)
        boundary = ok & (frac >= 0.5 - 1e-7) & (frac <= 0.5 + 1e-7)
    if boundary.any():
        r_arr = np.broadcast_to(np.asarray(ratios, dtype=float), pre.shape)
        for idx in np.nonzero(boundary)[0]:
            out[idx] = limit_price(
                float(pre[idx]), float(r_arr[idx]), up=up, code=code
            )
    return out


def clamp_price_to_limits(
    price: float,
    *,
    high_limit: float = 0.0,
    low_limit: float = 0.0,
) -> float:
    """把限价裁剪到交易所允许区间 [跌停价, 涨停价]。超界则截断，不拒单。"""
    try:
        px = float(price)
    except (TypeError, ValueError):
        return float("nan")
    if not math.isfinite(px) or px <= 0:
        return float("nan")
    try:
        hi = float(high_limit or 0.0)
        lo = float(low_limit or 0.0)
    except (TypeError, ValueError):
        hi = lo = 0.0
    if hi > 0:
        px = min(px, hi)
    if lo > 0:
        px = max(px, lo)
    return px


def _price_at_limit_down(
    code: str,
    price: float,
    *,
    pre_close: float,
    low_limit: float,
) -> bool:
    if price <= 0:
        return False
    pure = normalize_code(str(code).split(".")[0])
    if pre_close > 0 and is_limit_down(pure, pre_close, price):
        return True
    if low_limit > 0 and price <= low_limit + 1e-4:
        return True
    return False


def _price_at_limit_up(
    code: str,
    price: float,
    *,
    pre_close: float,
    high_limit: float,
) -> bool:
    if price <= 0:
        return False
    pure = normalize_code(str(code).split(".")[0])
    if pre_close > 0 and is_limit_up(pure, pre_close, price):
        return True
    if high_limit > 0 and price + 1e-4 >= high_limit:
        return True
    return False


def quote_at_limit_down_for_buy(code: str, quote: dict) -> bool:
    """买单风控：开盘价或现价任一在跌停 → 拒绝买入。"""
    try:
        pre = float(quote.get("lastClose") or 0.0)
        low_lim = float(quote.get("lowLimit") or 0.0)
        open_px = float(quote.get("open") or 0.0)
        last = float(quote.get("lastPrice") or 0.0)
    except (TypeError, ValueError):
        return False
    if open_px > 0 and _price_at_limit_down(code, open_px, pre_close=pre, low_limit=low_lim):
        return True
    if last > 0 and _price_at_limit_down(code, last, pre_close=pre, low_limit=low_lim):
        return True
    return False


def quote_at_limit_up_for_sell(code: str, quote: dict) -> bool:
    """卖单风控：开盘价或现价任一在涨停 → 拒绝卖出。"""
    try:
        pre = float(quote.get("lastClose") or 0.0)
        high_lim = float(quote.get("highLimit") or 0.0)
        open_px = float(quote.get("open") or 0.0)
        last = float(quote.get("lastPrice") or 0.0)
    except (TypeError, ValueError):
        return False
    if open_px > 0 and _price_at_limit_up(code, open_px, pre_close=pre, high_limit=high_lim):
        return True
    if last > 0 and _price_at_limit_up(code, last, pre_close=pre, high_limit=high_lim):
        return True
    return False


def is_limit_up(
    code: str,
    pre_close: float,
    price: float,
    trade_date: Optional[str] = None,
    name: str = "",
) -> bool:
    """价格是否封在涨停价（含一价涨停）。"""
    try:
        px = float(price)
        pre = float(pre_close)
    except (TypeError, ValueError):
        return False
    if not (px > 0) or not (pre > 0):
        return False
    lim = limit_price(pre, limit_ratio(code, trade_date, name), up=True, code=code)
    return math.isfinite(lim) and px + 1e-6 >= lim


def is_limit_down(
    code: str,
    pre_close: float,
    price: float,
    trade_date: Optional[str] = None,
    name: str = "",
) -> bool:
    """价格是否封在跌停价。收盘封跌停视为卖不出。"""
    try:
        px = float(price)
        pre = float(pre_close)
    except (TypeError, ValueError):
        return False
    if not (px > 0) or not (pre > 0):
        return False
    lim = limit_price(pre, limit_ratio(code, trade_date, name), up=False, code=code)
    return math.isfinite(lim) and px <= lim + 1e-6


def raw_price(price: float, adj_factor=None) -> float:
    """前复权价 → 当时真实成交价（到 0.001）。因子缺失时按未复权处理。"""
    try:
        factor = float(adj_factor)
    except (TypeError, ValueError):
        factor = 1.0
    if not math.isfinite(factor) or factor <= 0:
        factor = 1.0
    return round(float(price) / factor, 3)


def is_equity_etf(code: str) -> bool:
    """场内 ETF（股票/跨境/商品等）。买卖有佣金，没有股票印花税。"""
    c = normalize_code(code)
    return len(c) == 6 and c.startswith(("15", "16", "51", "56", "58"))


def average_rank_percentile(values: dict) -> dict:
    """平均秩百分位，0=最弱，100=最强。并列取平均秩，按样本数而不是不同取值个数。"""
    finite = []
    for key, raw in (values or {}).items():
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val):
            finite.append((key, val))
    n = len(finite)
    if n == 0:
        return {}
    if n == 1:
        return {finite[0][0]: 100.0}
    finite.sort(key=lambda item: item[1])
    out = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and finite[j + 1][1] == finite[i][1]:
            j += 1
        avg_rank = (i + 1 + j + 1) / 2.0
        pct = (avg_rank - 1.0) / (n - 1) * 100.0
        for k in range(i, j + 1):
            out[finite[k][0]] = pct
        i = j + 1
    return out


def buy_shares(code: str, raw_shares: int) -> int:
    """买入申报股数。主板/ETF 整手 100；科创板 200 股起，超过后可以 1 股递增。"""
    try:
        shares = int(raw_shares)
    except (TypeError, ValueError):
        return 0
    if shares <= 0:
        return 0
    c = normalize_code(code)
    if c.startswith("688"):
        return shares if shares >= 200 else 0
    return (shares // 100) * 100


def sell_shares(code: str, want: int, position: int, can_use: Optional[int] = None) -> int:
    """卖出申报股数，不超过持仓和可用（T+1）。

    主板不足 100 的余股只能整笔卖出。科创板可用不足 200 时必须一次卖光；
    卖完后若剩余不足 200 且不为 0，改为卖出全部可用。
    """
    try:
        want_n = int(want)
        pos_n = int(position)
    except (TypeError, ValueError):
        return 0
    tradable = pos_n
    if can_use is not None:
        try:
            tradable = min(pos_n, int(can_use))
        except (TypeError, ValueError):
            tradable = pos_n
    if want_n <= 0 or tradable <= 0:
        return 0
    want_n = min(want_n, tradable)
    c = normalize_code(code)
    if c.startswith("688"):
        if tradable < 200:
            return tradable if want_n >= tradable else 0
        if want_n < 200:
            return 0
        if 0 < tradable - want_n < 200:
            return tradable
        return want_n
    if want_n >= tradable:
        return tradable
    return (want_n // 100) * 100

def ensure_ohlcv_sorted(df):
    """保证 OHLCV DataFrame 按 trade_date 升序；无该列则原样返回。"""
    if df is None or getattr(df, "empty", True):
        return df
    if "trade_date" not in df.columns:
        return df
    try:
        if df["trade_date"].is_monotonic_increasing:
            return df
    except Exception:
        pass
    return df.sort_values("trade_date").reset_index(drop=True)

def ohlcv_asof(df, trade_date: Optional[str], *, require_exact: bool = True):
    """
    将 OHLCV 截到 trade_date（含）并保证升序。

    Args:
        require_exact: True 时要求末行日期恰好等于 trade_date（停牌/缺日则返回 None），
                       避免用更早 bar 冒充当日截面。
    """
    if df is None or getattr(df, "empty", True):
        return None
    if not trade_date or "trade_date" not in getattr(df, "columns", []):
        # 调用方要求「恰好当日」但没有日期列时，不能把整段历史当成当日。
        if require_exact and trade_date:
            return None
        return ensure_ohlcv_sorted(df)

    td = normalize_date(trade_date)
    # 快路径：列已按日期升序，且末行是标准 YYYY-MM-DD 字符串且 <= td。
    # 此时 mask 全为 True（无需 astype/map/loc/reset_index），直接原对象返回。
    # 预计算每日切片（slice_preloaded_data 按 bisect_right(dates, td) 裁到当日）
    # 正好命中这条路径，单日 1.6 万次调用从 ~30s 降到几乎为 0。
    try:
        col = df["trade_date"]
        if col.is_monotonic_increasing:
            last_raw = col.iloc[-1]
            if type(last_raw) is str and len(last_raw) == 10 and last_raw[4] == "-" and last_raw[7] == "-":
                if last_raw <= td:
                    # 升序且末行 <= td ⇒ 全部行都 <= td，无需裁剪
                    if require_exact and last_raw != td:
                        return None
                    return df
                # last_raw > td：需要按日期切片，走下面的通用慢路径
    except Exception:
        pass
    out = ensure_ohlcv_sorted(df)
    dates = out["trade_date"].astype(str)
    # 兼容 YYYYMMDD
    dates_norm = dates.map(
        lambda x: normalize_date(x) if x and x[0:1].isdigit() else x
    )
    mask = dates_norm <= td
    if not bool(mask.any()):
        return None
    out = out.loc[mask].reset_index(drop=True)
    if out.empty:
        return None
    last = normalize_date(str(out["trade_date"].iloc[-1]))
    if require_exact and last != td:
        return None
    return out


def flow_docs_asof(
    day_docs: list,
    trade_date: Optional[str],
    *,
    require_exact: bool = True,
) -> list:
    """资金流文档截到 trade_date；require_exact 时末条必须等于当日。

    若文档本身无 trade_date 字段，视为调用方已按日对齐，原样返回。
    """
    if not day_docs:
        return []
    if not trade_date:
        return list(day_docs)
    if not any(d.get("trade_date") for d in day_docs):
        return list(day_docs)
    td = normalize_date(trade_date)
    kept = []
    for d in day_docs:
        dtd = normalize_date(str(d.get("trade_date", "") or ""))
        if not dtd or dtd > td:
            continue
        kept.append(d)
    if not kept:
        return []
    last = normalize_date(str(kept[-1].get("trade_date", "") or ""))
    if require_exact and last != td:
        return []
    return kept


# =========================== 市场判断 ===========================

def determine_market(code: str) -> str:
    """根据代码前缀判断 sh/sz（资金流接口需要）。"""
    c = normalize_code(code)
    if c.startswith('6'):
        return 'sh'
    return 'sz'


# 000xxx 段沪深指数与深市个股完全同码（例：000001 上证指数 vs 深市平安银行、
# 000300 沪深300 vs 深市宜华木业、000905 中证500 vs 深市金城股份 …），
# 因此按"6 位纯数字"是无法判定该 code 到底是指数还是股票的。
# 这里把指数专用段拆成两类：
#   - _UNAMBIGUOUS_INDEX_CODES：仅在指数命名空间存在的代码（399xxx/000688）
#   - _AMBIGUOUS_INDEX_CODES：与深市 000xxx 股票同码，必须带 SH 前缀才可判定为指数
_UNAMBIGUOUS_INDEX_CODES = frozenset({
    '399001', '399006', '399300', '399905',  # 深证系列指数
    '000688',                                 # 科创50（深市 000xxx 不含此码）
})
_AMBIGUOUS_INDEX_CODES = frozenset({
    '000001', '000016', '000300', '000852', '000905',  # 上证系列指数
})


def _extract_market_prefix(symbol: str) -> str:
    """提取显式市场前缀（SH/SZ/BJ）。无前缀返回空字符串。

    支持以下形态：
    - "SH000001" / "000001.SH" / "sh000001"
    - "000001"（无前缀）返回 ""
    """
    if not symbol:
        return ''
    s = str(symbol).strip().upper()
    for pref in ('SH', 'SZ', 'BJ'):
        if s.startswith(pref):
            return pref
    if '.' in s:
        suf = s.rsplit('.', 1)[1]
        if suf in ('SH', 'SZ', 'BJ'):
            return suf
    return ''


def is_index_code(code: str) -> bool:
    """判断是否为 A 股指数代码。

    规则（避免与深市 000xxx 段股票误判）：
    - 若 symbol 显式带 SH 前缀（如 "SH000001" / "000001.SH"）：属于任一指数集即 True
    - 若显式带 SZ/BJ 前缀：不属于指数集，一律 False
    - 若无市场前缀：只有 399xxx / 000688 这类"无歧义"指数段返回 True；
      000xxx 段（与深市股票同码）默认视为股票并返回 False。
      调用方若确实要按指数处理，请传入带 SH 前缀的完整 symbol。
    """
    if code is None:
        return False
    prefix = _extract_market_prefix(str(code))
    c = normalize_code(str(code))
    if not c:
        return False
    if prefix == 'SH':
        return c in _AMBIGUOUS_INDEX_CODES or c in _UNAMBIGUOUS_INDEX_CODES
    if prefix in ('SZ', 'BJ'):
        # 深/北市场不存在与 000xxx 指数冲突的指数命名空间；只有 399xxx 例外，
        # 但 399xxx 归深交所指数，不属于个股，此处一并按无前缀分支处理。
        return c in _UNAMBIGUOUS_INDEX_CODES
    # 无显式前缀：只承认无歧义段
    return c in _UNAMBIGUOUS_INDEX_CODES


# =========================== 通用排序和过滤 ===========================

def minmax_normalize(values_dict, default_val: float = 50.0) -> dict:
    """min-max 归一化转 0-100（跳过 nan 和 inf，确保数据有效）。

    所有因子模块统一使用此方法，避免多份重复实现。

    Args:
        values_dict: {key: float} 原始值字典
        default_val: 当所有值相同时返回的默认值

    Returns:
        {key: float} 归一化后的分值字典（0~100 范围）
    """
    if not values_dict:
        return {}
    clean = {
        k: float(v)
        for k, v in values_dict.items()
        if v is not None and isinstance(v, (int, float)) and math.isfinite(v)
    }
    if not clean:
        return {}
    min_val = min(clean.values())
    max_val = max(clean.values())
    if max_val == min_val:
        return {k: default_val for k in clean}
    return {k: 100.0 * (v - min_val) / (max_val - min_val) for k, v in clean.items()}


def select_top_k(scores_dict, k: int):
    """按分数降序排序，取前 K 个。

    Args:
        scores_dict: {code: score} 字典
        k: 数量限制

    Returns:
        [(code, score), ...] 列表，按分数降序排列
    """
    if not scores_dict:
        return []
    return sorted(scores_dict.items(), key=lambda x: x[1], reverse=True)[:k]


def apply_blacklist_filter(scores_dict, blacklist_set):
    """从分数字典中过滤掉黑名单。

    Args:
        scores_dict: {code: score} 字典
        blacklist_set: {code, ...} 黑名单集合

    Returns:
        {code: score} 过滤后的字典
    """
    if not blacklist_set:
        return scores_dict
    return {k: v for k, v in scores_dict.items() if k not in blacklist_set}


def get_index_code_from_ohlcv_dict(index_ohlcv_dict):
    """从 {index_code: DataFrame} 字典中安全获取指数代码。

    Args:
        index_ohlcv_dict: {index_code: DataFrame} 字典

    Returns:
        str: 指数代码，若字典为空返回 ""
    """
    if not index_ohlcv_dict:
        return ""
    return list(index_ohlcv_dict.keys())[0]


def get_index_ohlcv_df(index_ohlcv_dict):
    """从 {index_code: DataFrame} 取指数行情：优先第一个 key，否则 399300。"""
    if not index_ohlcv_dict:
        return None
    code = get_index_code_from_ohlcv_dict(index_ohlcv_dict)
    df = index_ohlcv_dict.get(code) if code else None
    if df is None:
        df = index_ohlcv_dict.get("399300")
    return df


def to_float_or_none(val) -> Optional[float]:
    """安全转换为 float，NaN/None/非法值均返回 None。"""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return f


def passes_gate_value(val, gate: dict) -> bool:
    """通用配置驱动门禁条件判定：支持 finite / gt / gte / lt / lte / eq 操作符。"""
    op = str(gate.get("op", "gt")).strip().lower()
    if op == "finite":
        return to_float_or_none(val) is not None
    if op in ("gt", ">"):
        f = to_float_or_none(val)
        ref = to_float_or_none(gate.get("value", 0))
        return f is not None and ref is not None and f > ref
    if op in ("gte", ">="):
        f = to_float_or_none(val)
        ref = to_float_or_none(gate.get("value", 0))
        return f is not None and ref is not None and f >= ref
    if op in ("lt", "<"):
        f = to_float_or_none(val)
        ref = to_float_or_none(gate.get("value", 0))
        return f is not None and ref is not None and f < ref
    if op in ("lte", "<="):
        f = to_float_or_none(val)
        ref = to_float_or_none(gate.get("value", 0))
        return f is not None and ref is not None and f <= ref
    if op in ("eq", "=="):
        f = to_float_or_none(val)
        ref = to_float_or_none(gate.get("value"))
        return f is not None and ref is not None and f == ref
    return True


# 交易日历进程内缓存，内容来自 PostgreSQL trade_calendar。
# 新格式：(monotonic 时间戳, 开市日集合, 已同步年份集合)
# 旧测试可能仍注入 (时间戳, 开市日集合) 或再带一个覆盖上限日期。
_TRADE_CALENDAR_CACHE = None
_TRADE_CALENDAR_TTL_SECONDS = 3600.0


def invalidate_trade_calendar_cache() -> None:
    """日历重新落库后丢掉进程内缓存，下次判断重新读库。"""
    global _TRADE_CALENDAR_CACHE
    _TRADE_CALENDAR_CACHE = None


def _calendar_max_day(cache) -> Optional[str]:
    """旧缓存的覆盖上限（ISO 日期）；新缓存按年份判断，不走这里。"""
    if not cache:
        return None
    if len(cache) > 2 and isinstance(cache[2], str) and cache[2]:
        return str(cache[2])[:10]
    days = cache[1] if len(cache) > 1 else None
    if not days:
        return None
    try:
        return str(max(days))[:10]
    except Exception:
        return None


def _status_from_cache(cache, parsed) -> Optional[bool]:
    """用进程内缓存判断一天。年份未覆盖时返回 None。"""
    if not cache or len(cache) < 2:
        return None
    iso = parsed.isoformat()
    days = cache[1] or set()
    marker = cache[2] if len(cache) > 2 else None
    if isinstance(marker, set):
        if parsed.year not in marker:
            return None
        return iso in days
    max_day = _calendar_max_day(cache)
    if max_day is not None and iso > max_day:
        return None
    if not days and max_day is None:
        return False
    return iso in days


def _load_trade_calendar_cache():
    """从 trade_calendar 重载已同步年份。库不可用时返回 None。"""
    import time as _time

    from zstock.data_management.stores import calendar_store

    years = calendar_store.synced_years()
    days = set()
    for year in years:
        days.update(calendar_store.list_days(year))
    return (_time.monotonic(), days, set(years))


def trading_day_status(day: str):
    """确认 day 是否为 A 股交易日：True=交易日，False=非交易日，None=该年尚未同步。

    只读 PostgreSQL trade_calendar。某年没有同步记录时返回 None，
    不能把「表里没有这一天」或「周六日」自行判成休市。
    """
    import time as _time
    from datetime import date as _date

    global _TRADE_CALENDAR_CACHE
    try:
        parsed = _date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return None
    now = _time.monotonic()
    cache = _TRADE_CALENDAR_CACHE
    stale = (
        cache is None
        or len(cache) < 3
        or not isinstance(cache[2], set)
        or now - float(cache[0] or 0.0) > _TRADE_CALENDAR_TTL_SECONDS
    )
    if stale:
        try:
            cache = _load_trade_calendar_cache()
            _TRADE_CALENDAR_CACHE = cache
        except Exception:
            return None
    return _status_from_cache(cache, parsed)


def trading_day_status_cached(day: str):
    """只读交易日历进程内缓存，不在事件循环里查库。

    语义与 ``trading_day_status`` 一致（True/False/None）。
    缓存未预热、或该年尚未同步时返回 None。
    预热由调用方在 worker 线程里执行 ``trading_day_status``。
    """
    from datetime import date as _date

    try:
        parsed = _date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return None
    return _status_from_cache(_TRADE_CALENDAR_CACHE, parsed)


async def trading_day_status_async(day: str, *, timeout: float = 5.0):
    """事件循环里用的交易日判断：只读内存缓存，冷缓存才退到 worker 线程查一次。

    与 ``trading_day_status`` 语义一致（True/False/None）。async 路径禁止直接
    调同步版（akshare 无超时，会把事件循环卡死），统一走这里：
    - 缓存可用（``trading_day_status_cached``）直接返回，零 IO、不阻塞；
    - 缓存未预热（独立进程 / 预热失败）时用 ``to_thread`` 查一次并限时，
      超时或异常按未知（None）返回，由调用方按「日历不可用」保守处理。
    """
    import asyncio as _asyncio

    status = trading_day_status_cached(day)
    if status is not None:
        return status
    try:
        return await _asyncio.wait_for(
            _asyncio.to_thread(trading_day_status, day), timeout=timeout
        )
    except Exception:
        return None


def trade_calendar_cache_age():
    """进程内交易日历缓存年龄（秒）；尚未预热返回 None。"""
    import time as _time

    cache = _TRADE_CALENDAR_CACHE
    if not cache:
        return None
    return max(0.0, _time.monotonic() - float(cache[0] or 0.0))
