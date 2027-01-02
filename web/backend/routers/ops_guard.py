"""个人维护用的只读参数、实盘开关和手动备份入口。"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from zstock.common.config.strategy_config import load_strategy_params
from zstock.order_management.live_switch import read_live_switch, set_live_paused

router = APIRouter(prefix="/api/ops", tags=["ops-guard"])


class LiveSwitchBody(BaseModel):
    paused: bool
    reason: str = ""


def _pick(src: Dict[str, Any], keys: list[str]) -> Dict[str, Any]:
    return {key: src.get(key) for key in keys if key in src}


@router.get("/params")
async def production_params() -> Dict[str, Any]:
    params = load_strategy_params()
    book = params.get("book_regime") or {}
    brake = book.get("volatility_brake") or {}
    market = params.get("market_factors") or {}
    return {
        "version": params.get("version"),
        "strategy_name": params.get("strategy_name"),
        "description": params.get("description"),
        "market_factors": _pick(market, ["confirm_days", "index_code"]),
        "book_regime": {
            **_pick(
                book,
                [
                    "yellow_risk_scale",
                    "bond_code",
                    "bond30_code",
                    "gold_code",
                    "index_code",
                    "industry_etfs",
                    "low_vol_bond30_weight",
                    "low_vol_bond10_weight",
                    "low_vol_sleeve_weight",
                    "etf_hard_stop_pct",
                    "gold_hard_stop_pct",
                ],
            ),
            "volatility_brake": _pick(
                brake,
                [
                    "enabled",
                    "vol_window",
                    "lookback_days",
                    "regime_low_max",
                    "regime_high_min",
                    "low_regime_scale",
                    "normal_regime_scale",
                    "high_regime_scale",
                    "confirm_days",
                ],
            ),
        },
        "note": "只读。当前生产参数以 zstock/common/config/strategy_params.json 为准。",
    }


@router.get("/live-switch")
async def get_live_switch() -> Dict[str, Any]:
    return read_live_switch()


@router.post("/live-switch")
async def update_live_switch(body: LiveSwitchBody) -> Dict[str, Any]:
    return set_live_paused(body.paused, body.reason)


@router.post("/backup")
async def trigger_backup() -> Dict[str, Any]:
    from web.backend.db_backup import run_backup

    try:
        return await asyncio.to_thread(run_backup)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
