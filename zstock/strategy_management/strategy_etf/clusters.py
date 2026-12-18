"""行业 ETF 轮动：粗分主题簇（用于持仓分散，非动态相关矩阵）。"""

from __future__ import annotations

from typing import Dict, Mapping, Optional

from zstock.common.utils.common_utils import normalize_code

# 与生产池子一致；JSON 可用 industry_etf_clusters 覆盖/增补。
_DEFAULT_CLUSTERS: Dict[str, tuple[str, ...]] = {
    "finance": ("512880", "512800"),
    "consumer_health": ("159928", "512010"),
    "cycle": ("515220", "512400", "561360", "561170"),
    "growth": ("512480", "512660"),
}


def default_industry_etf_clusters() -> Dict[str, tuple[str, ...]]:
    return {k: tuple(v) for k, v in _DEFAULT_CLUSTERS.items()}


def resolve_cluster_of(params: Optional[dict]) -> Dict[str, str]:
    """ETF 代码 → 簇 id。开关关闭时返回空 dict（不施加约束）。"""
    from zstock.strategy_management.market_book import resolve_book_cfg

    cfg = resolve_book_cfg(params)
    if not bool(cfg.get("industry_cluster_cap_enabled", False)):
        return {}
    raw = cfg.get("industry_etf_clusters")
    clusters: Dict[str, tuple[str, ...]] = dict(_DEFAULT_CLUSTERS)
    if isinstance(raw, Mapping):
        for key, codes in raw.items():
            if not isinstance(codes, (list, tuple)):
                continue
            normed = tuple(
                normalize_code(str(c)) for c in codes if normalize_code(str(c))
            )
            if normed:
                clusters[str(key)] = normed
    out: Dict[str, str] = {}
    for cluster_id, codes in clusters.items():
        for code in codes:
            out[normalize_code(code)] = cluster_id
    return out


def apply_cluster_cap(
    chosen: list[str],
    ranked: list[tuple[float, str]],
    *,
    top_n: int,
    cluster_of: Mapping[str, str],
    max_per_cluster: int,
) -> list[str]:
    """在排名顺序下重建名单：每簇最多 max_per_cluster 只，尽量填满 top_n。"""
    if not cluster_of or max_per_cluster <= 0:
        return chosen
    order = [code for _score, code in ranked]
    rank_idx = {code: idx for idx, code in enumerate(order)}
    # 已选里排名靠前的先保留（再按簇上限筛），不足再从全序补足。
    seed = sorted(set(chosen), key=lambda c: rank_idx.get(c, 10_000))
    stream: list[str] = []
    seen: set[str] = set()
    for code in seed + order:
        if code in seen:
            continue
        seen.add(code)
        stream.append(code)

    picked: list[str] = []
    counts: Dict[str, int] = {}
    for code in stream:
        if len(picked) >= top_n:
            break
        cid = cluster_of.get(code, f"_solo_{code}")
        if counts.get(cid, 0) >= max_per_cluster:
            continue
        picked.append(code)
        counts[cid] = counts.get(cid, 0) + 1
    return picked
