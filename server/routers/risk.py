"""FastAPI routes for risk locks and drift monitor controls."""

import asyncio
import re
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException

from server.schemas import (
    CusumResetResponse,
    RiskLockCreateRequest,
    RiskLockCreateResponse,
    RiskLockDeleteResponse,
    RiskLockListResponse,
)

_PAIR_LOCK_RE = re.compile(r"^(?:\*|[A-Z0-9]{2,20})$")


def create_risk_router(
    *,
    executor: Any,
    db: Any,
    state: Any,
    require_auth: Callable[..., str],
    invalidate_ws_cache: Callable[..., None],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/risk", tags=["risk"])

    @router.get("/locks", response_model=RiskLockListResponse)
    async def list_risk_locks_endpoint(
        _token: str = Depends(require_auth),
    ) -> RiskLockListResponse:
        risk_manager = getattr(executor, "risk_manager", None) if executor is not None else None
        if risk_manager is not None and callable(getattr(risk_manager, "get_active_pair_locks", None)):
            locks = await asyncio.to_thread(risk_manager.get_active_pair_locks)
        elif db is not None and callable(getattr(db, "get_active_pair_locks", None)):
            locks = await asyncio.to_thread(db.get_active_pair_locks)
        else:
            locks = []
        return RiskLockListResponse(locks=locks)

    @router.post("/locks", response_model=RiskLockCreateResponse)
    async def create_risk_lock_endpoint(
        payload: RiskLockCreateRequest,
        _token: str = Depends(require_auth),
    ) -> RiskLockCreateResponse:
        risk_manager = getattr(executor, "risk_manager", None) if executor is not None else None
        if risk_manager is None or not callable(getattr(risk_manager, "lock_pair", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")

        symbol = payload.symbol.strip().upper()
        if not symbol or not _PAIR_LOCK_RE.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="symbol must be a valid pair or '*'")

        reason = str(payload.reason or "manual_ui").strip()[:120]
        entry = await asyncio.to_thread(
            risk_manager.lock_pair,
            symbol,
            payload.minutes,
            reason=reason,
        )
        invalidate_ws_cache()
        return RiskLockCreateResponse(status="locked", lock=entry)

    @router.delete("/locks/{symbol}", response_model=RiskLockDeleteResponse)
    async def delete_risk_lock_endpoint(
        symbol: str,
        _token: str = Depends(require_auth),
    ) -> RiskLockDeleteResponse:
        risk_manager = getattr(executor, "risk_manager", None) if executor is not None else None
        if risk_manager is None or not callable(getattr(risk_manager, "unlock_pair", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")

        clean_symbol = "*" if symbol.strip() in ("*", "_all", "ALL") else symbol.strip().upper()
        if not _PAIR_LOCK_RE.fullmatch(clean_symbol):
            raise HTTPException(status_code=400, detail="Invalid symbol format")

        removed = await asyncio.to_thread(risk_manager.unlock_pair, clean_symbol)
        invalidate_ws_cache()
        return RiskLockDeleteResponse(
            status="unlocked",
            symbol=clean_symbol,
            removed=bool(removed),
        )

    @router.post("/cusum/reset", response_model=CusumResetResponse)
    async def reset_cusum_endpoint(
        _token: str = Depends(require_auth),
    ) -> CusumResetResponse:
        risk_manager = getattr(executor, "risk_manager", None) if executor is not None else None
        if risk_manager is None or not callable(getattr(risk_manager, "reset_cusum", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")

        cusum_status = await asyncio.to_thread(risk_manager.reset_cusum)
        invalidate_ws_cache(priority=True)
        if hasattr(state, "add_log"):
            state.add_log("INFO", "CUSUM alpha-decay drift monitor reset via API")
        return CusumResetResponse(status="reset", cusum=cusum_status)

    return router
