"""Durable forwarding of mikveh webhooks to the gate."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory
from app.models import GateForward
from app.models.donation_receipt import new_uuid
from app.services.mikveh_gate_client import GateResponse, GateUnreachableError, post_to_gate

logger = logging.getLogger(__name__)

MIKVEH_SUBSCRIPTION_GROUPE = "מנוי מקווה חודש"
MIKVEH_BALANCE_GROUPE = "ערך צבור למקווה"
MIKVEH_GATE_GROUPES = frozenset({MIKVEH_SUBSCRIPTION_GROUPE, MIKVEH_BALANCE_GROUPE})

STATUS_PENDING = "pending"
STATUS_BLOCKED = "blocked"
STATUS_PROCESSED = "processed"
STATUS_DUPLICATE = "duplicate"
STATUS_USER_UNRESOLVED = "user_unresolved"
STATUS_IGNORED_CATEGORY = "ignored_category"

# 200 answers after which the transaction is never sent again.
FINAL_STATUSES = (
    STATUS_PROCESSED,
    STATUS_DUPLICATE,
    STATUS_USER_UNRESOLVED,
    STATUS_IGNORED_CATEGORY,
)
_CLEAR_BODY_STATUSES = {STATUS_PROCESSED, STATUS_DUPLICATE}

# Longer than the HTTP timeout, so a claimed row is not picked up while it is being sent.
LEASE = timedelta(minutes=2)
_BACKOFF_BASE_SECONDS = 60
_BACKOFF_MAX_SECONDS = 3600
# Leaves room for one last request inside the 300 second request limit.
_RUN_BUDGET_SECONDS = 200.0


@dataclass(frozen=True)
class _Claim:
    id: UUID
    transaction_id: str
    raw_body: bytes
    attempts: int


def should_forward_to_gate(payload: dict[str, Any]) -> bool:
    """Exact match only: no trimming, case folding, or partial match."""
    return payload.get("Groupe") in MIKVEH_GATE_GROUPES


def _groupe_for_log(payload: dict[str, Any]) -> str:
    groupe = payload.get("Groupe")
    return groupe if isinstance(groupe, str) else "-"


def gate_configured() -> bool:
    return bool(settings.mikveh_gate_webhook_url.strip())


def backoff(attempts: int) -> timedelta:
    exponent = min(max(attempts - 1, 0), 10)
    return timedelta(seconds=min(_BACKOFF_BASE_SECONDS * 2**exponent, _BACKOFF_MAX_SECONDS))


def next_status(response: GateResponse) -> str:
    """Map a gate answer to a final status, a retry (pending), or blocked."""
    if response.http_status == 200:
        for status in FINAL_STATUSES:
            if status in response.codes:
                return status
        return STATUS_BLOCKED
    if response.http_status >= 500 or response.http_status in {408, 429}:
        return STATUS_PENDING
    return STATUS_BLOCKED


class GateForwardService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def enqueue(
        self, *, transaction_id: str, raw_body: bytes, payload: dict[str, Any]
    ) -> UUID | None:
        """Save the webhook for the gate. Returns None when this transaction is already saved."""
        result = await self.db.execute(
            insert(GateForward)
            .values(
                id=new_uuid(),
                transaction_id=transaction_id,
                raw_body=raw_body,
                status=STATUS_PENDING,
                attempts=0,
                next_attempt_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=[GateForward.transaction_id])
            .returning(GateForward.id)
        )
        forward_id = result.scalar_one_or_none()
        await self.db.commit()
        logger.info(
            "gate forward %s transaction_id=%s groupe=%s last_num=%s",
            "queued" if forward_id else "already queued",
            transaction_id,
            _groupe_for_log(payload),
            _last_four(payload.get("LastNum")),
        )
        return forward_id

    async def deliver(self, forward_id: UUID) -> str | None:
        """Send one saved webhook if it is due. Returns its new status, or None if skipped."""
        if not gate_configured():
            logger.warning("gate forward waiting: MIKVEH_GATE_WEBHOOK_URL is not configured")
            return None
        claim = await self._claim(due_before=datetime.now(UTC), forward_id=forward_id)
        if claim is None:
            return None
        return await self._send(claim)

    async def retry_due(self) -> dict[str, Any]:
        """Send every webhook that was due when the run started, oldest first."""
        if not gate_configured():
            logger.warning("gate forward retry skipped: MIKVEH_GATE_WEBHOOK_URL is not configured")
            return await self._summary("not_configured")

        run_started = datetime.now(UTC)
        deadline = time.monotonic() + _RUN_BUDGET_SECONDS
        attempted = 0
        finished = 0
        while time.monotonic() < deadline:
            claim = await self._claim(due_before=run_started)
            if claim is None:
                break
            attempted += 1
            if await self._send(claim) in FINAL_STATUSES:
                finished += 1
        return await self._summary("ok", attempted=attempted, finished=finished)

    async def release_blocked(self) -> int:
        """Requeue rows the gate refused, after the cause (such as its IP allowlist) is fixed."""
        result = await self.db.execute(
            update(GateForward)
            .where(GateForward.status == STATUS_BLOCKED)
            .values(status=STATUS_PENDING, next_attempt_at=datetime.now(UTC))
            .returning(GateForward.id)
            .execution_options(synchronize_session=False)
        )
        released = len(result.all())
        await self.db.commit()
        logger.info("gate forward released blocked count=%s", released)
        return released

    async def _claim(self, *, due_before: datetime, forward_id: UUID | None = None) -> _Claim | None:
        """Take one due row and push its next attempt past the lease, in one statement."""
        due = (
            select(GateForward.id)
            .where(
                GateForward.status == STATUS_PENDING,
                GateForward.next_attempt_at <= due_before,
                GateForward.raw_body.is_not(None),
            )
            .order_by(GateForward.next_attempt_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if forward_id is not None:
            due = due.where(GateForward.id == forward_id)

        result = await self.db.execute(
            update(GateForward)
            .where(GateForward.id == due.scalar_subquery())
            .values(attempts=GateForward.attempts + 1, next_attempt_at=datetime.now(UTC) + LEASE)
            .returning(
                GateForward.id,
                GateForward.transaction_id,
                GateForward.raw_body,
                GateForward.attempts,
            )
            .execution_options(synchronize_session=False)
        )
        row = result.one_or_none()
        await self.db.commit()
        if row is None or row.raw_body is None:
            return None
        return _Claim(
            id=row.id,
            transaction_id=row.transaction_id,
            raw_body=row.raw_body,
            attempts=row.attempts,
        )

    async def _send(self, claim: _Claim) -> str:
        http_status: int | None = None
        try:
            response = await post_to_gate(claim.raw_body)
        except GateUnreachableError as exc:
            status = STATUS_PENDING
            code: str | None = str(exc)
        else:
            http_status = response.http_status
            status = next_status(response)
            code = "/".join(response.codes) or None

        values: dict[str, Any] = {
            "status": status,
            "last_http_status": http_status,
            "last_code": code[:100] if code else None,
        }
        if status == STATUS_PENDING:
            values["next_attempt_at"] = datetime.now(UTC) + backoff(claim.attempts)
        if status in _CLEAR_BODY_STATUSES:
            values["raw_body"] = None
        await self.db.execute(
            update(GateForward)
            .where(GateForward.id == claim.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await self.db.commit()

        logger.log(
            _log_level(status),
            "gate forward result transaction_id=%s groupe=%s http_status=%s code=%s status=%s attempts=%s",
            claim.transaction_id,
            _groupe_from_body(claim.raw_body),
            http_status,
            code,
            status,
            claim.attempts,
        )
        return status

    async def _summary(self, status: str, *, attempted: int = 0, finished: int = 0) -> dict[str, Any]:
        result = await self.db.execute(
            select(GateForward.status, func.count())
            .where(GateForward.status.in_((STATUS_PENDING, STATUS_BLOCKED)))
            .group_by(GateForward.status)
        )
        counts = {row[0]: row[1] for row in result.all()}
        return {
            "status": status,
            "attempted": attempted,
            "finished": finished,
            "pending": counts.get(STATUS_PENDING, 0),
            "blocked": counts.get(STATUS_BLOCKED, 0),
        }


def _log_level(status: str) -> int:
    if status == STATUS_BLOCKED:
        return logging.ERROR
    if status in {STATUS_PENDING, STATUS_USER_UNRESOLVED, STATUS_IGNORED_CATEGORY}:
        return logging.WARNING
    return logging.INFO


def _groupe_from_body(raw_body: bytes) -> str:
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "-"
    if not isinstance(payload, dict):
        return "-"
    return _groupe_for_log(payload)


def _last_four(value: object) -> str:
    digits = "".join(char for char in str(value or "") if char.isdigit())
    return digits[-4:] or "-"


async def forward_to_gate_background(forward_id: UUID) -> None:
    """Background entrypoint with its own DB session. Failures stay queued for the retry job."""
    try:
        async with async_session_factory() as session:
            await GateForwardService(session).deliver(forward_id)
    except Exception:
        logger.exception("gate forward attempt failed for forward_id=%s", forward_id)
