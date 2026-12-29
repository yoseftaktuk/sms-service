import hashlib
import hmac
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models import DonationReceipt, GateForward
from tests.gate_support import BALANCE, GATE_URL, SUBSCRIPTION, FakeGate, gate_reply, subscription_body

WEBHOOK_PATH = "/api/v1/webhooks/nedarim/transactions"
RETRY_PATH = "/api/v1/jobs/gate-forward-retry"
SECRET = "whsec_test_secret"
AUTH = {"Authorization": "Bearer expected-token"}


@pytest.fixture
def receipts(monkeypatch, db_session):
    """Configure the app, share the test session with background tasks, and stub the SMS task."""
    monkeypatch.setattr(settings, "nedarim_webhook_secret", SECRET)
    monkeypatch.setattr(settings, "sync_job_token", "expected-token")
    monkeypatch.setattr(settings, "mikveh_gate_webhook_url", GATE_URL)

    @asynccontextmanager
    async def shared_session():
        yield db_session

    monkeypatch.setattr("app.services.gate_forward_service.async_session_factory", shared_session)
    task = AsyncMock()
    monkeypatch.setattr("app.api.v1.endpoints.transactions.process_donation_receipt_background", task)
    return task


def _install(monkeypatch, *replies) -> FakeGate:
    gate = FakeGate(*replies)
    monkeypatch.setattr("app.services.mikveh_gate_client.httpx.AsyncClient", gate.client_factory())
    return gate


async def _post(client, body: bytes, *, signature: str | None = None):
    ts = str(int(time.time()))
    digest = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return await client.post(
        WEBHOOK_PATH,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Nedarim-Timestamp": ts,
            "X-Nedarim-Signature": signature or f"v1={digest}",
        },
    )


async def _queued(db_session) -> int:
    return await db_session.scalar(select(func.count()).select_from(GateForward))


async def test_subscription_is_forwarded_unchanged_and_still_gets_a_receipt(
    client, receipts, monkeypatch, db_session
):
    gate = _install(monkeypatch, gate_reply(200, "processed"))
    body = subscription_body(Phone="0522514139")

    response = await _post(client, body)

    assert response.status_code == 200
    assert isinstance(response.json()["WEBDocID"], int)
    assert [request.content for request in gate.requests] == [body]
    receipts.assert_awaited_once()


async def test_balance_groupe_is_forwarded_unchanged_and_still_gets_a_receipt(
    client, receipts, monkeypatch, db_session
):
    gate = _install(monkeypatch, gate_reply(200, "processed"))
    body = subscription_body(Groupe=BALANCE, Phone="0522514139")

    response = await _post(client, body)

    assert response.status_code == 200
    assert isinstance(response.json()["WEBDocID"], int)
    assert [request.content for request in gate.requests] == [body]
    receipts.assert_awaited_once()
    assert await _queued(db_session) == 1


@pytest.mark.parametrize(
    "groupe",
    ["תרומה לבית הכנסת", f"{SUBSCRIPTION} ", f"{BALANCE} ", "מנוי מקווה שנה", None],
)
async def test_other_groupe_is_not_forwarded(client, receipts, monkeypatch, db_session, groupe):
    gate = _install(monkeypatch, gate_reply(200, "processed"))

    response = await _post(client, subscription_body(Groupe=groupe))

    assert response.status_code == 200
    assert gate.requests == []
    assert await _queued(db_session) == 0


async def test_invalid_signature_is_not_forwarded(client, receipts, monkeypatch, db_session):
    gate = _install(monkeypatch, gate_reply(200, "processed"))

    response = await _post(client, subscription_body(), signature="v1=invalid")

    assert response.status_code == 401
    assert gate.requests == []
    assert await _queued(db_session) == 0


async def test_repeated_webhook_is_sent_once(client, receipts, monkeypatch, db_session):
    gate = _install(monkeypatch, gate_reply(200, "duplicate"))

    first = await _post(client, subscription_body())
    second = await _post(client, subscription_body())

    assert first.status_code == second.status_code == 200
    assert len(gate.requests) == 1
    assert await _queued(db_session) == 1


async def test_subscription_is_forwarded_when_the_receipt_was_already_sent(
    client, receipts, monkeypatch, db_session
):
    gate = _install(monkeypatch, gate_reply(200, "processed"))
    db_session.add(DonationReceipt(transaction_id="123456", status="sent"))
    await db_session.commit()

    response = await _post(client, subscription_body())

    assert response.status_code == 200
    assert len(gate.requests) == 1
    receipts.assert_not_awaited()


@pytest.mark.parametrize("failure", [gate_reply(500, "failed"), httpx.ConnectError("down")])
async def test_nedarim_gets_200_when_the_gate_fails_and_the_job_retries(
    client, receipts, monkeypatch, db_session, failure
):
    gate = _install(monkeypatch, failure, gate_reply(200, "processed"))
    # No wait between attempts, so the job can retry straight away.
    monkeypatch.setattr("app.services.gate_forward_service._BACKOFF_MAX_SECONDS", 0)
    body = subscription_body()

    response = await _post(client, body)
    assert response.status_code == 200
    assert len(gate.requests) == 1

    retry = await client.post(RETRY_PATH, headers=AUTH)

    assert retry.status_code == 200
    assert retry.json() == {
        "status": "ok",
        "released": 0,
        "attempted": 1,
        "finished": 1,
        "pending": 0,
        "blocked": 0,
    }
    assert [request.content for request in gate.requests] == [body, body]


async def test_job_releases_blocked_only_when_asked(client, receipts, monkeypatch):
    gate = _install(monkeypatch, gate_reply(403, "bad_ip"), gate_reply(200, "processed"))
    await _post(client, subscription_body())

    plain = await client.post(RETRY_PATH, headers=AUTH)
    assert plain.json()["blocked"] == 1
    assert len(gate.requests) == 1

    released = await client.post(f"{RETRY_PATH}?release_blocked=true", headers=AUTH)
    assert released.json()["released"] == 1
    assert released.json()["finished"] == 1
    assert len(gate.requests) == 2


async def test_job_requires_the_token(client, receipts, monkeypatch):
    assert (await client.post(RETRY_PATH)).status_code == 401
    wrong = await client.post(RETRY_PATH, headers={"Authorization": "Bearer unexpected-tok"})
    assert wrong.status_code == 401
    monkeypatch.setattr(settings, "sync_job_token", "")
    assert (await client.post(RETRY_PATH, headers=AUTH)).status_code == 503
