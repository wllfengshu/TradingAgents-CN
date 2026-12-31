"""
策略配置单一访问层（Single Source of Truth）。

所有策略参数都从 zstock/common/config/strategy_params.json 读取，各层禁止自行写死。

对外提供：
- load_strategy_params()         读并缓存原始配置 JSON；可传入备用文件路径
- get_market_factors_config()    派生 M1 均线窗口、带宽与仓位缩放
- layer_factor_list()            从 active_factors 取单层因子列表（扁平 list）
- resolve_active_factors()       各层因子清单
- build_runtime_config()         派生各阶段运行态配置
- resolve_runtime_config()       统一解析：完整 JSON 派生 / 深合并覆盖 / 默认 SSOT
- get_book_regime_config()       派生账户层（红黄绿）阈值与标的
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_STRATEGY_PARAMS_PATH = Path(__file__).resolve().parent / "strategy_params.json"
_params_cache: Optional[Dict[str, Any]] = None
# 缓存对应的文件签名 (mtime_ns, size)：配置在进程启动后被修改（如 20:00 夜跑
# 前调整参数、回滚版本）时，下一次 load_strategy_params() 自动重新读盘，
# 避免长时间运行的 Web 后端一直用启动时的旧配置算影子账/信号。
_params_cache_sig: Optional[Tuple[int, int]] = None
_market_factors_cfg_cache: Optional[Dict[str, Any]] = None


def _file_sig(path: Path) -> Optional[Tuple[int, int]]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _clear_cache() -> None:
    """测试夹具用：清空缓存，强制下次重新读盘。"""
    global _params_cache, _params_cache_sig, _market_factors_cfg_cache
    _params_cache = None
    _params_cache_sig = None
    _market_factors_cfg_cache = None


def load_strategy_params(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """读策略参数 JSON。

    path 为 None：读生产 SSOT（按文件 mtime/size 校验的进程内缓存；文件被
    修改后自动失效重读）。
    path 有值：读指定文件，不写入缓存（网格搜索 / 消融实验）。
    """
    if path is not None:
        p = Path(path)
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    global _params_cache, _params_cache_sig, _market_factors_cfg_cache
    sig = _file_sig(_STRATEGY_PARAMS_PATH)
    if _params_cache is not None and sig is not None and sig == _params_cache_sig:
        return _params_cache

    try:
        with open(_STRATEGY_PARAMS_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.error("❌ 加载策略参数失败: %s, %s", _STRATEGY_PARAMS_PATH, e)
        raise RuntimeError(f"strategy_params 加载失败: {_STRATEGY_PARAMS_PATH}") from e
    if _params_cache_sig is not None and sig != _params_cache_sig:
        logger.info(
            "策略参数文件已变更，重新加载: %s (sig %s -> %s)",
            _STRATEGY_PARAMS_PATH, _params_cache_sig, sig,
        )
    _params_cache = loaded
    _params_cache_sig = sig if sig is not None else _file_sig(_STRATEGY_PARAMS_PATH)
    # 派生缓存基于旧配置，必须随原始配置一起失效。
    _market_factors_cfg_cache = None
    return _params_cache




def get_market_factors_config(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """派生 M1 均线灯的窗口、带宽与仓位缩放（进程内缓存）。

    必须先走 ``load_strategy_params()``
    的文件签名校验，再决定是否命中派生缓存，否则改 json 后不重启进程不生效。
    """
    global _market_factors_cfg_cache
    src = params
    if src is None:
        src = load_strategy_params()
        if _market_factors_cfg_cache is not None:
            return _market_factors_cfg_cache
    cfg = (src or {}).get("market_factors") or {}
    out = {
        "ma_window": int(cfg.get("ma_window", 120)),
        "trend_band": float(cfg.get("trend_band", 0.03)),
        "trend_band_green": float(cfg.get("trend_band_green", cfg.get("trend_band", 0.03))),
    }
    if params is None:
        _market_factors_cfg_cache = out
    return out


def layer_factor_list(active_factors: Optional[Dict[str, Any]], layer: str) -> list:
    """sector/dragon/force 因子列表；active_factors 各层统一为扁平 list。"""
    block = (active_factors or {}).get(layer)
    return list(block) if isinstance(block, list) else []


def get_book_regime_config(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """账户层（红黄绿）完整阈值：JSON book_regime 覆盖，缺省与历史代码常量对齐。"""
    src = params if params is not None else load_strategy_params()
    br = (src or {}).get("book_regime") or {}
    # 2026-12-13：默认值和 strategy_params.json 的 book_regime.industry_etfs
    # 保持同步（标普500换成银行，见 book_codes.py 的改动说明）——这个默认值
    # 只在 JSON 没有这个键时才会用到，正常情况下读的是 JSON 里的真实列表。
    industry = br.get("industry_etfs") or [
        "159928",
        "512010",
        "512880",
        "512660",
        "512400",
        "512480",
        "515220",
        "561170",
        "561360",
        "512800",
    ]
    return {
        "enabled": bool(br.get("enabled", False)),
        "min_utilization": float(br.get("min_utilization", 0.90)),
        "rebalance_band": float(br.get("rebalance_band", 0.03)),
        "bond_code": str(br.get("bond_code") or "511260"),
        "bond_fallback": str(br.get("bond_fallback") or "511010"),
        "bond30_code": str(br.get("bond30_code") or "511090"),
        "gold_code": str(br.get("gold_code") or "518880"),
        "index_code": str(br.get("index_code") or "399300"),
        "industry_etfs": tuple(str(x) for x in industry),
        "mom_window": int(br.get("mom_window", 20)),
        "vol_window": int(br.get("vol_window", 20)),
        "top_n": int(br.get("top_n", 4)),
        "rank_buffer": int(br.get("rank_buffer", 2)),
        "max_weight": float(br.get("max_weight", 0.40)),
        "min_history": int(br.get("min_history", 60)),
        "industry_rel_index_gate": float(br.get("industry_rel_index_gate", 0.0)),
        "industry_exit_confirm_days": int(br.get("industry_exit_confirm_days", 2) or 0),
        "gold_ma_short": int(br.get("gold_ma_short", 20) or 20),
        "gold_ma_trend": int(br.get("gold_ma_trend", 60) or 60),
        # 2026-12-18：低波黄金 30% 机动档——收盘连续 N 日跌破/站上短均线才
        # 出场/进场（方案 A）；0 表示仅双均线、不做价格确认。
        "gold_price_confirm_days": int(br.get("gold_price_confirm_days", 2) or 0),
        "etf_hard_stop_enabled": bool(br.get("etf_hard_stop_enabled", True)),
        "etf_hard_stop_pct": float(br.get("etf_hard_stop_pct", -0.06) or -0.06),
        # 2026-12-12 新增：低波防御 sleeve 的三档权重，之前硬编码在
        # strategy_low/allocation.py 的模块常量里（WEIGHT_30Y/WEIGHT_10Y/
        # WEIGHT_SLEEVE），JSON 配置改了不会有任何效果。默认值和原硬编码值
        # 完全一致，不改变现有行为，只是现在可以通过配置覆盖。
        # 2026-12-12 修复：原来写成 `float(br.get(key, default) or default)`，
        # `0.0 or default` 在 Python 里会返回 default——如果有人故意把某一档
        # 配成 0%（比如想把 30 年国债这档权重完全让给另外两档），这个 `or`
        # 会把显式的 0 悄悄改回旧默认值，和配置本身的意图相反。改成不带
        # `or` 的写法，和本函数其余键（如 rebalance_band）的处理方式一致：
        # 只有键缺失时才落回默认值，键存在时（哪怕是 0）原样使用。
        "low_vol_bond30_weight": float(br.get("low_vol_bond30_weight", 0.35)),
        "low_vol_bond10_weight": float(br.get("low_vol_bond10_weight", 0.35)),
        "low_vol_sleeve_weight": float(br.get("low_vol_sleeve_weight", 0.30)),
    }


def resolve_active_factors(
    params: Optional[Dict[str, Any]] = None,
    regime: str | None = None,
    grade: Optional[str] = None,
) -> Dict[str, Any]:
    """各层因子清单（深拷贝，调用方可以放心改）。"""
    _ = regime, grade
    src = params if params is not None else load_strategy_params()
    return copy.deepcopy(src.get("active_factors") or {})


def _copy_section(params: Dict[str, Any], key: str) -> Dict[str, Any]:
    raw = params.get(key) or {}
    return copy.deepcopy(raw) if isinstance(raw, dict) else {}


def looks_like_strategy_params(d: Optional[Dict[str, Any]]) -> bool:
    """完整 strategy_params 形（相对已派生 runtime）。

    runtime 也含 portfolio / final_score，故用信号层键区分：
    backtest / sector_layer / active_factors 只出现在原始 JSON。
    """
    if not d:
        return False
    return "backtest" in d or "sector_layer" in d or "active_factors" in d


def _deep_merge_dicts(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并 dict；override 赢。list/标量整段替换。"""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k in out and isinstance(v, dict) and isinstance(out[k], dict):
            out[k] = _deep_merge_dicts(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def build_runtime_config(params: Optional[Dict[str, Any]] = None) -> Dict[str, Dict]:
    """由原始 JSON 派生 pipeline / 回测 / API 共用的运行态配置。

    派生段与透传段（book_regime 等）必须同包返回，避免「带完整 JSON 的回测」
    和「只拿 runtime 的隔夜/API」行为分叉。
    """
    params = params if params is not None else load_strategy_params()

    tov = params.get("turnover_control", {})
    exit_rules = params.get("exit_rules", {})
    backtest = params.get("backtest", {})

    return {
        "turnover_control": {
            "fee_rate": float(backtest.get("fee_rate", 0.0015)),
            # 2026-12-13 新增：之前这里只派生了股票的fee_rate,ETF独立佣金率
            # （backtest.etf_fee_rate）从来没有被派生进turnover_control,导致
            # StrategyPipeline自己构造TurnoverController时（pipeline.py
            # __init__,不经过Backtester）拿不到这个值,会静默落回和股票相同
            # 的fee_rate——只有Backtester.__init__会在构造完StrategyPipeline
            # 之后手动把真实ETF费率patch回去,所以这个问题之前只在"绕开
            # Backtester直接构造StrategyPipeline"的路径（生产实盘/web后端）
            # 里存在,回测数字本身不受影响。缺省时落回fee_rate,不改变没有
            # 配置etf_fee_rate时的行为。
            "etf_fee_rate": float(backtest.get("etf_fee_rate", backtest.get("fee_rate", 0.0015))),
            "stamp_tax": float(
                tov.get("stamp_tax", backtest.get("stamp_tax", 0.0005))
            ),
            **{
                key: float(tov.get(key, backtest.get(key, 0.0)))
                for key in ("slippage_buy_bps", "slippage_low_vol_bps")
            },
        },
        "exit_rules": {
            "hard_stop_loss_pct": float(exit_rules.get("hard_stop_loss_pct", -0.08)),
            "hard_stop_enabled": bool(exit_rules.get("hard_stop_enabled", True)),
            "trend_exit_enabled": bool(exit_rules.get("trend_exit_enabled", True)),
            "min_stock_price": float(exit_rules.get("min_stock_price", 5)),
            "trend_trail_enabled": bool(exit_rules.get("trend_trail_enabled", True)),
            "trend_trail_pct": float(exit_rules.get("trend_trail_pct", -0.05)),
            "trend_trail_requires_profit": bool(
                exit_rules.get("trend_trail_requires_profit", True)
            ),
            "trend_trail_arm_min_profit_pct": float(
                exit_rules.get("trend_trail_arm_min_profit_pct", 0.05)
            ),
        },
        "final_score": _copy_section(params, "final_score"),
        "portfolio": _copy_section(params, "portfolio"),
        "market_selection": _copy_section(params, "market_selection"),
        "market_factors": _copy_section(params, "market_factors"),
        "book_regime": _copy_section(params, "book_regime"),
    }


def resolve_runtime_config(
    override: Optional[Dict[str, Any]] = None,
    *,
    base_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict]:
    """信号 / 执行 / 回测共用的运行态解析入口。

    - override 为空：由 base_params（None 则生产 SSOT）派生
    - override 形如完整 strategy_params：先深合并到 base_params 再派生（不丢宿主配置）
    - 否则：深合并到 base 派生结果上（局部旋钮覆盖）
    """
    if looks_like_strategy_params(override):
        if base_params:
            merged = _deep_merge_dicts(base_params, override)  # type: ignore[arg-type]
            return build_runtime_config(merged)
        return build_runtime_config(override)
    base = build_runtime_config(base_params)
    if not override:
        return base
    return _deep_merge_dicts(base, override)

