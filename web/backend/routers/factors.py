from __future__ import annotations

from fastapi import APIRouter, Query

from web.backend.factor_catalog import catalog_by_layer, list_factor_catalog

router = APIRouter(prefix="/api/factors", tags=["factors"])


@router.get("/catalog")
async def get_catalog(
    catalog_only: bool = Query(
        False,
        description="True 仅策略可选因子；False 返回因子库全量（含内部/市场层）",
    ),
):
    return {
        "items": list_factor_catalog(catalog_only=catalog_only),
        "by_layer": catalog_by_layer(catalog_only=catalog_only),
    }
