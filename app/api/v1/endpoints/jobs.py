"""Hourly Nedarim external-income sync."""

from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.schemas.job import AchnasotSyncResponse, GateForwardRetryResponse
from app.services.achnasot_sync_service import AchnasotSyncService
from app.services.gate_forward_service import GateForwardService
from app.services.nedarim_client import NedarimApiError

logger = logging.getLogger(__name__)

router = APIRouter()


def _authorized(authorization: str | None) -> bool:
    if not authorization:
        return False
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    expected = settings.sync_job_token
    if len(token) != len(expected):
        return False
    return secrets.compare_digest(token, expected)


@router.post("/achnasot-sync", response_model=AchnasotSyncResponse)
async def achnasot_sync(
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
) -> AchnasotSyncResponse:
    logger.info(
        "achnasot sync job started authorization_present=%s",
        bool(authorization),
    )
    if not settings.sync_job_token:
        logger.warning("achnasot sync rejected: sync job token not configured")
        raise HTTPException(status_code=503, detail="Sync job token not configured")
    if not _authorized(authorization):
        logger.warning("achnasot sync rejected: invalid sync token")
        raise HTTPException(status_code=401, detail="Invalid sync token")
    if not settings.nedarim_api_password:
        logger.warning("achnasot sync rejected: nedarim api password not configured")
        raise HTTPException(status_code=503, detail="Nedarim API password not configured")

    try:
        result = await AchnasotSyncService(db).sync()
    except NedarimApiError as exc:
        logger.warning("achnasot sync failed: %s", exc)
        raise HTTPException(status_code=502, detail="Nedarim request failed") from exc
    logger.info(
        "achnasot sync job finished status=%s last_id=%s fetched=%s sent=%s",
        result["status"],
        result["last_id"],
        result["fetched"],
        result["sent"],
    )
    return AchnasotSyncResponse.model_validate(result)


@router.post("/gate-forward-retry", response_model=GateForwardRetryResponse)
async def gate_forward_retry(
    release_blocked: bool = False,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
) -> GateForwardRetryResponse:
    """Resend saved mikveh subscriptions that the gate has not handled yet."""
    if not settings.sync_job_token:
        logger.warning("gate forward retry rejected: sync job token not configured")
        raise HTTPException(status_code=503, detail="Sync job token not configured")
    if not _authorized(authorization):
        logger.warning("gate forward retry rejected: invalid sync token")
        raise HTTPException(status_code=401, detail="Invalid sync token")

    service = GateForwardService(db)
    released = await service.release_blocked() if release_blocked else 0
    result = await service.retry_due()
    logger.info(
        "gate forward retry finished status=%s released=%s attempted=%s finished=%s pending=%s blocked=%s",
        result["status"],
        released,
        result["attempted"],
        result["finished"],
        result["pending"],
        result["blocked"],
    )
    return GateForwardRetryResponse(released=released, **result)
