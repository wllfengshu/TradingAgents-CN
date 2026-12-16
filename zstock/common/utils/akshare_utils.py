"""
akshare 数据获取工具。

东财/akshare 的日线、板块、交易状态。历史行情和资金流优先走 stockdb。

约定：
- 股票代码统一使用 6 位纯数字，对外返回也是这个格式。
- 日期参数接受 'YYYY-MM-DD' 或 'YYYYMMDD'，内部统一转换。
"""
from __future__ import annotations
import time as _time
import logging
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from .common_utils import (
    determine_market,
    is_index_code,
    limit_up_threshold,
    normalize_code,
    normalize_date,
    to_yyyymmdd,
)

logger = logging.getLogger(__name__)

_ak = None
_ak_lock = threading.Lock()
# 全市场快照缓存（60秒 TTL），避免 fetch_trade_status 每只都拉全市场
_spot_cache: Dict[str, Any] = {'data': None, 'ts': 0.0}
_spot_lock = threading.Lock()
_SPOT_CACHE_TTL = 60  # 秒

def _get_ak():
    global _ak
    if _ak is not None:
        return _ak
    with _ak_lock:
        if _ak is not None:
            return _ak
        try:
            import akshare as ak
            _ak = ak
            return ak
        except ImportError as e:
            raise RuntimeError(
                "akshare 未安装，请执行: pip install akshare"
            ) from e


# ============================== 行情接口 ==============================

def _get_spot_snapshot(ak) -> pd.DataFrame:
    """获取全市场实时快照（带 60 秒缓存），避免重复拉取。"""
    now = _time.time()
    cached = _spot_cache.get('data')
    if cached is not None and (now - _spot_cache['ts']) < _SPOT_CACHE_TTL:
        return cached
    with _spot_lock:
        # double-check：持锁前可能已被其他线程刷新
        cached = _spot_cache.get('data')
        if cached is not None and (_time.time() - _spot_cache['ts']) < _SPOT_CACHE_TTL:
            return cached
        try:
            spot = ak.stock_zh_a_spot_em()
            if spot is not None and not spot.empty:
                _spot_cache['data'] = spot
                _spot_cache['ts'] = _time.time()
                return spot
        except Exception as e:
            logger.debug(f"_get_spot_snapshot 失败: {e}")
        return _spot_cache.get('data') or pd.DataFrame()


def _build_name_cache(ak) -> Dict[str, str]:
    """一次性拉取全市场代码→名称映射（复用缓存快照），供批量场景复用。"""
    try:
        spot = _get_spot_snapshot(ak)
        if spot is not None and not spot.empty:
            return dict(zip(spot['代码'].astype(str), spot['名称'].astype(str)))
    except Exception as e:
        logger.error(f"_build_name_cache 失败: {e}")
    return {}


# 新浪指数日线接口在不同 akshare 版本里名字不一样：本机 1.18.94 只有
# stock_zh_index_daily，部分版本改名为 index_zh_daily_sina。写死任何一个都会
# 让另一个环境直接 AttributeError（2026-12-15 指数降级路径整体失效就是这个
# 原因），所以按可用性探测，先试新名字再退回旧名字。
_SINA_INDEX_DAILY_FUNCS = ('index_zh_daily_sina', 'stock_zh_index_daily')

# 腾讯指数日线（补新浪当日滞后用）。2026-12-16：新浪 sz399300 收盘后仍停在
# 12-15，而腾讯 sh000300 已有 12-16，导致沪深300 不落库、影子账锁在旧交易日、
# 夜跑整体判 error。腾讯接口比新浪更新快，且支持窗口参数（不拉 20+ 年全历史）。
_TX_INDEX_DAILY_FUNCS = ('stock_zh_index_daily_tx',)

# fetch_index_daily 统一输出列（不产出 amount：新浪无成交额，腾讯的 amount 实为
# 成交量，不能当成交额写进库）
_INDEX_DAILY_COLS = [
    'code', 'name', 'trade_date', 'open', 'high', 'low', 'close', 'volume', 'preClose',
]


def _resolve_index_daily_func(ak, func_names):
    for func_name in func_names:
        func = getattr(ak, func_name, None)
        if func is not None:
            return func
    return None


def _resolve_sina_index_daily_func(ak):
    return _resolve_index_daily_func(ak, _SINA_INDEX_DAILY_FUNCS)


def _index_market_prefix(c: str) -> str:
    """指数市场前缀：899xxx 北证 → bj；000xxx 上证 → sh；其余（399xxx）→ sz。"""
    if c.startswith('899'):
        return 'bj'
    if c.startswith('000'):
        return 'sh'
    return 'sz'


def _window_norm(start_date: str, end_date: str) -> tuple:
    st = to_yyyymmdd(start_date)
    et = to_yyyymmdd(end_date)
    return f"{st[:4]}-{st[4:6]}-{st[6:]}", f"{et[:4]}-{et[4:6]}-{et[6:]}"


def _fetch_index_daily_sina(ak, c: str, start_date: str, end_date: str) -> pd.DataFrame:
    """新浪指数日线：全历史 → 算 preClose → 按窗口过滤。volume 单位为股。"""
    func = _resolve_sina_index_daily_func(ak)
    if func is None:
        logger.warning(
            f"fetch_index_daily(指数 {c}) 新浪源不可用: 当前 akshare 缺少 "
            f"{'/'.join(_SINA_INDEX_DAILY_FUNCS)}"
        )
        return pd.DataFrame()
    market = _index_market_prefix(c)
    try:
        df = func(symbol=f"{market}{c}")
    except Exception as e:
        logger.warning(f"fetch_index_daily(指数 {c}) 新浪源失败: {e}")
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy().rename(columns={'date': 'trade_date'})
    df['trade_date'] = pd.to_datetime(df['trade_date'], errors='coerce').dt.strftime('%Y-%m-%d')
    # 先在全量历史上算 preClose 再按窗口过滤，避免窗口首行 preClose 为 NaN
    df = df.sort_values('trade_date').reset_index(drop=True)
    df['preClose'] = df['close'].shift(1)
    start_norm, end_norm = _window_norm(start_date, end_date)
    return df[(df['trade_date'] >= start_norm) & (df['trade_date'] <= end_norm)].copy()


def _fetch_index_daily_tx(ak, c: str, start_date: str, end_date: str) -> pd.DataFrame:
    """腾讯指数日线，补新浪 T 日未更新的缺口。

    腾讯接口返回 date/open/close/high/low/amount，其中 amount 实际是成交量（手），
    ×100 换算成股，与新浪 / stockdb 口径对齐；它不是成交额，因此本函数不产出
    amount 列（避免把成交量误写成成交额落库）。支持 start_date/end_date
    （YYYYMMDD）按年份窗口拉取，老版本不支持时退回全历史。
    """
    func = _resolve_index_daily_func(ak, _TX_INDEX_DAILY_FUNCS)
    if func is None:
        return pd.DataFrame()
    market = _index_market_prefix(c)
    st = to_yyyymmdd(start_date)
    et = to_yyyymmdd(end_date)
    symbol = f"{market}{c}"
    try:
        df = func(symbol=symbol, start_date=st, end_date=et)
    except TypeError:
        try:
            df = func(symbol=symbol)
        except Exception as e:
            logger.warning(f"fetch_index_daily(指数 {c}) 腾讯源失败: {e}")
            return pd.DataFrame()
    except Exception as e:
        logger.warning(f"fetch_index_daily(指数 {c}) 腾讯源失败: {e}")
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy().rename(columns={'date': 'trade_date', 'amount': 'volume'})
    df['trade_date'] = pd.to_datetime(df['trade_date'], errors='coerce').dt.strftime('%Y-%m-%d')
    df = df.dropna(subset=['trade_date'])
    # 腾讯按年份拉会多带窗口外数据，本地再过滤一次
    start_norm, end_norm = _window_norm(start_date, end_date)
    df = df[(df['trade_date'] >= start_norm) & (df['trade_date'] <= end_norm)]
    if df.empty:
        return pd.DataFrame()
    df['volume'] = pd.to_numeric(df['volume'], errors='coerce') * 100
    df = df.sort_values('trade_date').reset_index(drop=True)
    return df[[col for col in ('trade_date', 'open', 'high', 'low', 'close', 'volume') if col in df.columns]]


def fetch_index_daily(
    code: str,
    start_date: str,
    end_date: str,
    name: str = '',
) -> pd.DataFrame:
    """
    获取指数日线（新浪财经指数历史行情 + 腾讯源补当日缺口）。

    不经过 is_index_code 判定，任意指数代码都可调用（含 899xxx 北证系列，
    如 899050 北证50——它不在 common_utils 的指数代码集合里）。
    供 fetch_ohlcv 指数分支和 sync_ohlcv 指数同步的降级路径共用。

    新浪接口函数名随 akshare 版本变化（见 _SINA_INDEX_DAILY_FUNCS），两个名字都是
    「symbol 传市场前缀 + 代码、返回全历史、列 date/open/high/low/close/volume」，
    没有 amount，因此本函数也不输出 amount 列；volume 单位为股，与 stockdb
    个股口径一致。窗口过滤在本地按 trade_date 完成（接口不吃 start/end）。

    新浪源在收盘后数小时才更新当日指数（2026-12-16 实测 sz399300 只到 12-15），
    会让沪深300 当天不落库、影子账与夜跑连锁失败。因此额外取腾讯源，只把新浪
    缺失的交易日补进来；新浪已有的日期一律保留原值，历史数据与口径不受影响。

    Returns:
        DataFrame，列：code, name, trade_date(YYYY-MM-DD), open, high, low,
        close, volume, preClose。无数据返回空 DataFrame。
    """
    ak = _get_ak()
    c = normalize_code(code)
    if not c:
        return pd.DataFrame()

    sina = _fetch_index_daily_sina(ak, c, start_date, end_date)
    tx = _fetch_index_daily_tx(ak, c, start_date, end_date)

    if sina is None or sina.empty:
        base = tx
    else:
        base = sina
    if base is None or base.empty:
        return pd.DataFrame()

    base = base.copy()
    base['code'] = c
    base['name'] = name
    if 'preClose' not in base.columns:
        base = base.sort_values('trade_date').reset_index(drop=True)
        base['preClose'] = base['close'].shift(1)

    # 只补新浪没有的交易日，给新增行按合并后的时间序列算 preClose
    if sina is not None and not sina.empty and tx is not None and not tx.empty:
        have = set(base['trade_date'].astype(str))
        extra = tx[~tx['trade_date'].astype(str).isin(have)].copy()
        if not extra.empty:
            seq = pd.concat(
                [base[['trade_date', 'close']], extra[['trade_date', 'close']]],
                ignore_index=True,
            ).sort_values('trade_date').reset_index(drop=True)
            prev = dict(zip(seq['trade_date'], seq['close'].shift(1)))
            extra['preClose'] = extra['trade_date'].map(prev)
            extra['code'] = c
            extra['name'] = name
            base = pd.concat([base, extra], ignore_index=True)
            logger.info(
                "fetch_index_daily(指数 %s) 新浪源滞后，腾讯源补齐 %s 个交易日: %s",
                c, len(extra), ",".join(extra['trade_date'].astype(str)),
            )

    base = base.sort_values('trade_date').reset_index(drop=True)
    return base[[col for col in _INDEX_DAILY_COLS if col in base.columns]]


# 新浪个股日线接口名同样随 akshare 版本变化：本机 1.18.94 是
# stock_zh_a_daily，部分版本改名为 stock_zh_a_hist_sina（多一个固定的
# period 参数）。值是该名字额外需要的 kwargs。
_STOCK_DAILY_FUNCS = {
    'stock_zh_a_hist_sina': {'period': 'daily'},
    'stock_zh_a_daily': {},
}


def _call_stock_daily(ak, full_code: str, start: str, end: str, adjust: str) -> pd.DataFrame:
    for func_name, extra_kwargs in _STOCK_DAILY_FUNCS.items():
        func = getattr(ak, func_name, None)
        if func is None:
            continue
        return func(
            symbol=full_code,
            start_date=start,
            end_date=end,
            adjust=adjust,
            **extra_kwargs,
        )
    raise RuntimeError(f"当前 akshare 缺少 {'/'.join(_STOCK_DAILY_FUNCS)}，无法获取个股日线")


def fetch_ohlcv(
    symbol: str,
    start_date: str,
    end_date: str,
    adjust: str = 'qfq',
    name: str = '',
) -> pd.DataFrame:
    """
    获取单只股票日线 OHLCV 数据（使用新浪财经接口，稳定性优于东方财富）。

    Returns:
        DataFrame，列：code, trade_date(YYYY-MM-DD), open, high, low, close,
        volume, amount, preClose。无数据返回空 DataFrame。
    """
    # 保留原始 symbol 以便正确识别显式指数标记（如 "SH000001"）；
    # normalize_code 会剥掉市场前缀，因此需要在剥离前先做指数判定。
    raw_symbol = symbol
    code = normalize_code(symbol)

    # ── 指数走专用接口 ──
    # 显式带 SH 前缀（含 "SH000001"、"000001.SH"）或属于无歧义指数段时才走指数分支。
    # 深市 000xxx 段股票（如 000001 平安银行）默认按股票处理，避免历史缓存被指数曲线污染。
    if is_index_code(raw_symbol):
        return fetch_index_daily(code, start_date, end_date, name=name)

    # ── 个股走新浪接口 ──
    ak = _get_ak()
    st = to_yyyymmdd(start_date)
    et = to_yyyymmdd(end_date)
    if code.startswith('6') or code.startswith('9'):
        market = 'sh'
    else:
        market = 'sz'
    full_code = f"{market}{code}"

    try:
        # 新浪个股日线的函数名同样随 akshare 版本变化，按可用性探测（见
        # _STOCK_DAILY_FUNCS）；两个名字接口语义一致，只有历史版本多了一个
        # 固定的 period="daily" 参数。返回列 date/open/high/low/close/
        # volume/amount（没有 preClose，下面 shift(1) 兜底）。
        df = _call_stock_daily(ak, full_code, st, et, adjust)
    except Exception as e:
        logger.warning(f"fetch_ohlcv({code}) 失败: {e}")
        return pd.DataFrame()

    if df is None or df.empty:
        return pd.DataFrame()

    df = df.copy()
    # 新浪接口返回英文列名
    df = df.rename(columns={'date': 'trade_date'})

    # trade_date 统一为字符串 YYYY-MM-DD
    df['trade_date'] = pd.to_datetime(df['trade_date'], errors='coerce').dt.strftime('%Y-%m-%d')
    df['code'] = code
    df['name'] = name

    # preClose：用 close.shift(1) 近似
    if 'preClose' not in df.columns:
        df = df.sort_values('trade_date').reset_index(drop=True)
        df['preClose'] = df['close'].shift(1)

    cols = ['code', 'name', 'trade_date', 'open', 'high', 'low', 'close', 'volume', 'amount', 'preClose']
    df = df[[c for c in cols if c in df.columns]].reset_index(drop=True)
    return df


def fetch_ohlcv_batch(
    symbols: List[str],
    start_date: str,
    end_date: str,
    adjust: str = 'qfq',
) -> pd.DataFrame:
    """
    批量获取多只股票的日线 OHLCV 数据。

    Returns:
        DataFrame，列：code, name, trade_date(YYYY-MM-DD), open, high, low, close,
        volume, amount, preClose。所有股票纵向拼接，无数据返回空 DataFrame。
    """
    if not symbols:
        return pd.DataFrame()
    ak = _get_ak()
    name_cache = _build_name_cache(ak)
    frames = []
    for s in symbols:
        code = normalize_code(s)
        df = fetch_ohlcv(s, start_date, end_date, adjust, name=name_cache.get(code, ''))
        if not df.empty:
            frames.append(df)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


# ============================== 股票列表 ==============================

def fetch_all_stocks(trade_date: Optional[str] = None) -> List[Dict[str, str]]:
    """获取全 A 股列表（沪深所有 A 股，含创业板/科创板/北交所，含 ST）。
    返回 [{'code': '000001', 'name': '平安银行'}, ...]
    """
    ak = _get_ak()
    try:
        df = ak.stock_info_a_code_name()
    except Exception as e:
        logger.error(f"fetch_all_stocks 获取股票列表失败: {e}")
        return []
    if df is None or df.empty:
        return []
    out: List[Dict[str, str]] = []
    for _, row in df.iterrows():
        code = normalize_code(str(row.get('code', '')))
        name = str(row.get('name', ''))
        if not code:
            continue
        out.append({'code': code, 'name': name})
    return out


# ============================== 板块接口 ==============================

def _em_call(func, *args, retries: int = 2, delay: float = 8.0, **kwargs):
    """调用东方财富(EM)接口，失败后退避重试。"""
    last_exc = None
    for i in range(retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_exc = e
            if i < retries - 1:
                _time.sleep(delay * (i + 1))
    raise last_exc


def fetch_sector_list(sector_type: str = 'all') -> List[Dict[str, str]]:
    """
    获取板块列表。优先使用东方财富(EM)接口，失败则降级到同花顺(THS)接口。

    Args:
        sector_type: 'all' / 'concept' / 'industry'

    Returns:
        List[{sector_code, sector_name, sector_type}]
    """
    ak = _get_ak()
    result: List[Dict[str, str]] = []

    def _add_em(df, stype: str):
        if df is None or df.empty:
            return
        for _, row in df.iterrows():
            code = str(row.get('板块代码', '')).strip()
            name = str(row.get('板块名称', '')).strip()
            if code and name:
                result.append({'sector_code': code, 'sector_name': name, 'sector_type': stype})

    def _add_ths_concept(df):
        if df is None or df.empty:
            return
        for _, row in df.iterrows():
            # THS 返回列名为 'name' / 'code'
            name = str(row.get('name', row.get('概念名称', ''))).strip()
            if name:
                result.append({'sector_code': name, 'sector_name': name, 'sector_type': 'concept'})

    def _add_ths_industry(df):
        if df is None or df.empty:
            return
        for _, row in df.iterrows():
            name = str(row.get('name', row.get('行业名称', row.get('板块名称', '')))).strip()
            if name:
                result.append({'sector_code': name, 'sector_name': name, 'sector_type': 'industry'})

    # ── 概念板块 ──
    if sector_type in ('all', 'concept'):
        em_ok = False
        try:
            df = _em_call(ak.stock_board_concept_name_em)
            _add_em(df, 'concept')
            em_ok = bool(result)
            if em_ok:
                logger.info(f"概念板块(EM): {len(result)} 个")
        except Exception as e:
            logger.error(f"概念板块(EM)失败，降级到THS: {e}")

        if not em_ok:
            try:
                df = ak.stock_board_concept_name_ths()
                before = len(result)
                _add_ths_concept(df)
                logger.info(f"概念板块(THS): {len(result) - before} 个")
            except Exception as e:
                logger.error(f"概念板块(THS)也失败: {e}")

    # ── 行业板块 ──
    if sector_type in ('all', 'industry'):
        before = len(result)
        em_ok = False
        try:
            df = _em_call(ak.stock_board_industry_name_em)
            _add_em(df, 'industry')
            em_ok = len(result) > before
            if em_ok:
                logger.info(f"行业板块(EM): {len(result) - before} 个")
        except Exception as e:
            logger.error(f"行业板块(EM)失败，降级到THS: {e}")

        if not em_ok:
            try:
                df = ak.stock_board_industry_name_ths()
                before2 = len(result)
                _add_ths_industry(df)
                logger.info(f"行业板块(THS): {len(result) - before2} 个")
            except Exception as e:
                logger.warning(f"行业板块(THS)也失败: {e}")

    return result


_sector_name_to_code: Dict[str, Dict[str, str]] = {'concept': {}, 'industry': {}}


def _lookup_sector_code(sector_name: str, sector_type: Optional[str]) -> Optional[str]:
    """按板块名称反查 EM 板块代码（BKxxxx），结果缓存，查不到返回 None。"""
    cache = _sector_name_to_code.get(sector_type or 'concept')
    if cache is None:
        return None
    if sector_name in cache:
        return cache[sector_name] or None
    try:
        if sector_type in (None, 'concept', 'all'):
            df = _em_call(_get_ak().stock_board_concept_name_em)
            if df is not None and not df.empty:
                cache = _sector_name_to_code.setdefault('concept', {})
                for _, row in df.iterrows():
                    nm = str(row.get('板块名称', '')).strip()
                    cd = str(row.get('板块代码', '')).strip()
                    if nm:
                        cache[nm] = cd
        if sector_type in (None, 'industry', 'all'):
            df = _em_call(_get_ak().stock_board_industry_name_em)
            if df is not None and not df.empty:
                cache = _sector_name_to_code.setdefault('industry', {})
                for _, row in df.iterrows():
                    nm = str(row.get('板块名称', '')).strip()
                    cd = str(row.get('板块代码', '')).strip()
                    if nm:
                        cache[nm] = cd
    except Exception as e:
        logger.warning(f"fetch_sector_stocks: 板块名称反查 BK 代码失败 ({sector_name}): {e}")
    return cache.get(sector_name) or None


def _is_em_code(sector_code: str) -> bool:
    """判断是否为东方财富板块代码（BK 开头的纯ASCII字符串）。"""
    return bool(sector_code) and sector_code.upper().startswith('BK') and sector_code.isascii()


def fetch_sector_stocks(
    sector_code: str,
    trade_date: Optional[str] = None,
    sector_name: Optional[str] = None,
    sector_type: Optional[str] = None,
) -> List[str]:
    """
    获取板块成分股代码列表（6 位代码）。
    - sector_code 为 BK 开头时使用 EM 接口；
    - sector_code 为中文名称时使用 THS 接口。

    Args:
        sector_code: 板块代码（如 BK0977）或板块名称
        trade_date: 交易日期（akshare 不支持历史成分，忽略）
        sector_name: 板块名称（如 "人工智能"），当 sector_code 为 BK 代码时必须提供
        sector_type: 'concept' / 'industry'，提供后直接走对应接口，省一半请求
    """
    ak = _get_ak()

    def _extract_codes(df) -> List[str]:
        if df is None or df.empty:
            return []
        for col in ('代码', 'code'):
            if col in df.columns:
                return [normalize_code(str(c)) for c in df[col].dropna()]
        return []

    # 根据 sector_type 选择 API 顺序
    def _em_funcs():
        if sector_type == 'concept':
            return [ak.stock_board_concept_cons_em]
        if sector_type == 'industry':
            return [ak.stock_board_industry_cons_em]
        return [ak.stock_board_concept_cons_em, ak.stock_board_industry_cons_em]

    # EM 路径（BK 代码）
    if _is_em_code(sector_code):
        query_name = sector_name or sector_code
        if not sector_name:
            logger.warning(f"fetch_sector_stocks({sector_code}): BK代码需要配合sector_name使用")
        for em_func in _em_funcs():
            try:
                df = _em_call(em_func, symbol=query_name, retries=2, delay=5.0)
                codes = _extract_codes(df)
                if codes:
                    return codes
            except Exception:
                pass
        logger.warning(f"fetch_sector_stocks({sector_code}, name={sector_name}) EM接口失败")
        return []

    # 中文名称：成分股只能走 EM 接口，但 EM 要求 BK 代码/板块标识。
    # THS 没有可用的成分股接口（stock_board_concept_info_ths 返回的是板块
    # 汇总统计而非成分股），所以先按名称反查 EM 的 BK 代码（优先用板块列表
    # 阶段缓存好的映射，避免额外请求），拿到后再走 EM 成分股接口；拿不到
    # BK 代码时再尝试直接传名称（akshare 部分版本支持按名称检索板块）。
    bk_code = _lookup_sector_code(sector_code, sector_type)
    if bk_code:
        try:
            if sector_type == 'industry':
                df = _em_call(ak.stock_board_industry_cons_em, symbol=bk_code, retries=2, delay=5.0)
            else:
                df = _em_call(ak.stock_board_concept_cons_em, symbol=bk_code, retries=2, delay=5.0)
            codes = _extract_codes(df)
            if codes:
                return codes
        except Exception as e:
            logger.warning(f"fetch_sector_stocks({sector_code}) 经 BK 代码({bk_code})查询失败: {e}")
    else:
        # BK 反查失败（常见于 EM 限流）：中文名称直接传给 EM 成分股接口，
        # akshare 会先按名称在 push2 检索板块标识，多试几个函数提高成功率。
        for em_func in (ak.stock_board_concept_cons_em, ak.stock_board_industry_cons_em):
            try:
                df = _em_call(em_func, symbol=sector_code, retries=2, delay=3.0)
                codes = _extract_codes(df)
                if codes:
                    return codes
            except Exception:
                pass

    # EM 全部失败时降级到 THS：stock_board_concept_info_ths 在部分 akshare
    # 版本返回成分股明细（列含「代码」），能用则用；返回板块汇总统计（列是
    # 「项目/值」）时 _extract_codes 自然返回空，不影响。
    for ths_func in (
        getattr(ak, 'stock_board_concept_info_ths', None),
        getattr(ak, 'stock_board_industry_info_ths', None),
    ):
        if ths_func is None:
            continue
        try:
            df = ths_func(symbol=sector_code)
            codes = _extract_codes(df)
            if codes:
                return codes
        except Exception:
            pass

    logger.warning(f"fetch_sector_stocks({sector_code}) 未获取到成分股")
    return []


# ============================== 交易状态接口 ==============================
# 资金流统一走 stockdb_utils.StockDbClient.get_money_flow → sync_capital_flow

def fetch_trade_status(symbol: str, trade_date: str) -> Optional[Dict[str, Any]]:
    """
    获取股票交易状态（is_st, is_suspended, is_limit_up, is_limit_down 等）。

    注意：akshare 无法精确判断历史日期的涨停/停牌，此处基于当日实时快照估算。
    """
    ak = _get_ak()
    code = normalize_code(symbol)
    td = to_yyyymmdd(trade_date)

    # 基本信息（名称、上市日期）
    name = ''
    open_date = ''
    try:
        info_df = ak.stock_individual_info_em(symbol=code)
        if info_df is not None and not info_df.empty:
            def _get_item(item_name):
                row = info_df[info_df['item'] == item_name]
                return str(row['value'].iloc[0]) if not row.empty else ''
            name      = _get_item('股票简称')
            open_date = _get_item('上市时间').replace('-', '')
    except Exception as e:
        logger.debug(f"fetch_trade_status 获取基本信息失败 ({code}): {e}")

    is_st = 'ST' in name.upper()

    # 上市天数
    days_listed = 0
    if len(open_date) == 8 and open_date.isdigit():
        try:
            open_dt = datetime.strptime(open_date, '%Y%m%d')
            ref_dt  = datetime.strptime(td, '%Y%m%d')
            days_listed = max((ref_dt - open_dt).days, 0)
        except Exception:
            pass

    # 实时快照：涨停/跌停/停牌
    last_price = pre_close = 0.0
    up_stop = down_stop = 0.0
    is_limit_up = is_limit_down = is_suspended = False

    try:
        spot = _get_spot_snapshot(ak)
        if spot is not None and not spot.empty:
            row = spot[spot['代码'] == code]
            if not row.empty:
                r = row.iloc[0]
                last_price = _spot_float(r.get('最新价'))
                pre_close = _spot_float(r.get('昨收'))
                high_limit = _spot_float(r.get('涨停价'))
                low_limit = _spot_float(r.get('跌停价'))
                # 部分版本 akshare 列名不同，兜底用 limit_up_threshold 统一阈值
                if high_limit == 0 and pre_close > 0:
                    thr = limit_up_threshold(code)
                    high_limit = round(pre_close * (1 + thr), 2)
                    low_limit  = round(pre_close * (1 - thr), 2)
                up_stop   = high_limit
                down_stop = low_limit
                # 与 fetch_trade_status_batch 一致：触及涨停价/跌停价即判定
                if high_limit > 0 and last_price > 0:
                    is_limit_up = last_price >= high_limit
                    is_limit_down = low_limit > 0 and last_price <= low_limit
                elif pre_close > 0 and last_price > 0:
                    pct = (last_price - pre_close) / pre_close
                    thr = limit_up_threshold(code)
                    is_limit_up = pct >= thr
                    is_limit_down = pct <= -thr
                # 成交量/额为 0：有上市天数时沿用「非新股」；否则与 batch 一样看额
                vol = _spot_float(r.get('成交量'))
                amount = _spot_float(r.get('成交额'))
                if vol == 0 and amount == 0:
                    is_suspended = days_listed > 5 if days_listed else True
                elif vol == 0 and days_listed > 5:
                    is_suspended = True
    except Exception as e:
        logger.debug(f"fetch_trade_status 获取实时快照失败 ({code}): {e}")

    return {
        'code':            code,
        'trade_date':      normalize_date(trade_date),
        'name':            name,
        'open_date':       open_date,
        'is_st':           is_st,
        'is_suspended':    is_suspended,
        'is_limit_up':     is_limit_up,
        'is_limit_down':   is_limit_down,
        'is_trading':      not is_suspended,
        'days_listed':     days_listed,
        'up_stop_price':   up_stop,
        'down_stop_price': down_stop,
        'pre_close':       pre_close,
    }


# ============================== 批量接口（一次拉全市场）==============================


def _spot_float(val: Any, default: float = 0.0) -> float:
    """快照字段转 float；保留 0（勿用 `x or default`，否则停牌量额会被当成缺失）。"""
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def fetch_trade_status_batch(
    codes: List[str], trade_date: str,
) -> Dict[str, Dict[str, Any]]:
    """
    批量获取交易状态：复用缓存的全市场快照，按 codes 过滤返回。

    Returns: {code: {trade_date, name, is_st, is_suspended, is_limit_up, ...}}
    """
    ak = _get_ak()
    td = normalize_date(trade_date)
    code_set = set(normalize_code(c) for c in codes)
    result: Dict[str, Dict[str, Any]] = {}

    try:
        spot = _get_spot_snapshot(ak)
    except Exception as e:
        logger.warning(f"fetch_trade_status_batch 获取全市场快照失败: {e}")
        return result

    if spot is None or spot.empty:
        return result

    for _, r in spot.iterrows():
        code = str(r.get('代码', '')).strip()
        if code not in code_set:
            continue
        name_full = str(r.get('名称', '')).strip()
        last_price = _spot_float(r.get('最新价'))
        pre_close = _spot_float(r.get('昨收'))
        high_limit = _spot_float(r.get('涨停价'))
        low_limit = _spot_float(r.get('跌停价'))
        vol = _spot_float(r.get('成交量'))

        is_st = 'ST' in name_full.upper()
        amount = _spot_float(r.get('成交额'))
        is_suspended = (vol == 0 and amount == 0)
        is_limit_up = False
        is_limit_down = False
        if high_limit > 0 and last_price > 0:
            is_limit_up   = last_price >= high_limit
            is_limit_down = low_limit > 0 and last_price <= low_limit
        elif pre_close > 0 and last_price > 0:
            pct = (last_price - pre_close) / pre_close
            # 用 common_utils.limit_up_threshold 统一多板块阈值（主板 9.5% /
            # 创业板+科创板 19.5% / 北交所 29.5%），避免各处硬编码分支遗漏板块。
            thr = limit_up_threshold(code)
            is_limit_up   = pct >=  thr
            is_limit_down = pct <= -thr

        result[code] = {
            'code': code,
            'trade_date': td,
            'name': name_full,
            'is_st': is_st,
            'is_suspended': is_suspended,
            'is_limit_up': is_limit_up,
            'is_limit_down': is_limit_down,
            'is_trading': not is_suspended,
            'days_listed': 0,
        }

    logger.info(f"fetch_trade_status_batch: 全市场 {len(spot)} 只, 匹配 {len(result)}/{len(code_set)} 只")
    return result
