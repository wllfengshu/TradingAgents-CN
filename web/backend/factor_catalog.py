"""因子勾选目录。只给 Web 接口用，从 FactorRegistry 读已登记的元数据。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from zstock.common.entity.factor_spec import FactorRegistry
from zstock.factor_management.registry_bootstrap import ensure_factors_loaded


def _enrich_row(item: Dict[str, Any]) -> Dict[str, Any]:
    """补齐 catalog/eval；Web 因子库不再依赖 regimes 分类。"""
    out = dict(item)
    spec = FactorRegistry.get(str(out.get("field") or ""))
    if spec is not None:
        out["catalog"] = bool(spec.catalog)
        out["eval"] = bool(spec.eval)
        # 以规格为准补全可能缺失字段
        out.setdefault("name_en", spec.name_en)
        out.setdefault("definition", spec.definition)
        out.setdefault("inputs", list(spec.inputs))
        out.setdefault("outputs", list(spec.outputs))
        out.setdefault("default_polarity", spec.default_polarity)
    else:
        out.setdefault("catalog", True)
        out.setdefault("eval", True)
        out.setdefault("name_en", "")
        out.setdefault("definition", "")
        out.setdefault("inputs", [])
        out.setdefault("outputs", [])
    # regimes 字段保留兼容旧元数据；UI 使用扁平 active_factors
    out.setdefault("regimes", [])
    return out


def list_factor_catalog(
    *,
    catalog_only: bool = True,
    layers: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """返回可选因子元数据。"""
    ensure_factors_loaded()
    rows = FactorRegistry.expand_rows(catalog_only=catalog_only, layers=layers)
    return [_enrich_row(r) for r in rows]


def catalog_by_layer(
    *,
    catalog_only: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {
        "sector": [],
        "dragon": [],
        "force": [],
        "market": [],
        "etf": [],
        "low": [],
    }
    for item in list_factor_catalog(catalog_only=catalog_only):
        layer = item["layer"]
        if layer in out:
            out[layer].append(dict(item))
    return out
