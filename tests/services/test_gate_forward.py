import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.models import GateForward
from app.services.gate_forward_service import GateForwardService, backoff, should_forward_to_gate
from tests.gate_support import BALANCE, GATE_URL, SUBSCRIPTION, FakeGate, gate_reply, subscription_body


@pytest.fixture
def use_gate(monkeypatch):
    monkeypatch.setattr(settings, "mikveh_gate_webhook_url", GATE_URL)

    def install(*replies) -> FakeGate:
        gate = FakeGate(*replies)
        monkeypatch.setattr("app.services.mikveh_gate_client.httpx.AsyncClient", gate.client_factory())
        return gate

    return install


async def _enqueue(db_session, body: bytes):
    payload = json.loads(body)
    return await GateForwardService(db_session).enqueue(
        transaction_id=payload["TransactionId"], raw_body=body, payload=payload
    )


async def _row(db_session, transaction_id: str = "123456") -> GateForward:
    result = await db_session.execute(
        select(GateForward)
        .where(GateForward.transaction_id == transaction_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _make_due(db_session) -> None:
    await db_session.execute(
        update(GateForward).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()


@pytest.mark.parametrize(
    ("groupe", "expected"),
    [
        (SUBSCRIPTION, True),
        (BALANCE, True),
        (f"{SUBSCRIPTION} ", False),
        (f" {SUBSCRIPTION}", False),
        (f"{BALANCE} ", False),
        (f" {BALANCE}", False),
        ("מנוי מקווה", False),
        ("מנוי מקווה שנה", False),
        ("ערך צבור", False),
        ("תרומה לבית הכנסת", False),
        ("", False),
        (None, False),
    ],
)
def test_only_the_exact_groupe_matches(groupe, expected):
    assert should_forward_to_gate({"Groupe": groupe}) is expected
    assert should_forward_to_gate({}) is False


async def test_sends_the_original_bytes_without_ip_headers(db_session, use_gate):
    gate = use_gate(gate_reply(200, "processed"))
    body = subscription_body()

    status = await GateForwardService(db_session).deliver(await _enqueue(db_session, body))

    assert status == "processed"
    [request] = gate.requests
    assert request.method == "POST"
    assert str(request.url) == GATE_URL
    assert request.content == body
    assert request.headers["content-type"] == "application/json"
    for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for", "ngrok-skip-browser-warning"):
        assert header not in request.headers
    row = await _row(db_session)
    assert row.raw_body is None
    assert row.last_http_status == 200


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://myself-prefix-freeware.ngrok-free.dev/api/payments/nedarim/webhook", "true"),
        ("https://ngrok-free.dev.example.com/webhook", None),
    ],
)
async def test_ngrok_header_only_for_an_ngrok_host(db_session, use_gate, monkeypatch, url, expected):
    gate = use_gate(gate_reply(200, "processed"))
    monkeypatch.setattr(settings, "mikveh_gate_webhook_url", url)

    await GateForwardService(db_session).deliver(await _enqueue(db_session, subscription_body()))

    assert gate.requests[0].headers.get("ngrok-skip-browser-warning") == expected


@pytest.mark.parametrize(
    "failure",
    [
        gate_reply(500, "failed"),
        httpx.Response(502, text="<html>bad gateway</html>"),
        httpx.Response(429),
        httpx.ReadTimeout("timeout"),
        httpx.ConnectError("refused"),
    ],
)
async def test_temporary_failure_is_retried_with_the_same_body(db_session, use_gate, failure):
    gate = use_gate(failure, gate_reply(200, "processed"))
    body = subscription_body()
    service = GateForwardService(db_session)

    assert await service.deliver(await _enqueue(db_session, body)) == "pending"
    assert (await service.retry_due())["attempted"] == 0  # still backing off

    await _make_due(db_session)
    result = await service.retry_due()

    assert result == {"status": "ok", "attempted": 1, "finished": 1, "pending": 0, "blocked": 0}
    assert [request.content for request in gate.requests] == [body, body]
    assert json.loads(gate.requests[1].content)["TransactionId"] == "123456"
    assert (await _row(db_session)).attempts == 2


@pytest.mark.parametrize("code", ["processed", "duplicate", "user_unresolved", "ignored_category"])
async def test_handled_transaction_is_never_sent_again(db_session, use_gate, code):
    gate = use_gate(gate_reply(200, code))
    service = GateForwardService(db_session)
    forward_id = await _enqueue(db_session, subscription_body())

    assert await service.deliver(forward_id) == code
    await _make_due(db_session)
    assert await _enqueue(db_session, subscription_body()) is None
    assert await service.deliver(forward_id) is None
    assert await service.release_blocked() == 0
    await service.retry_due()

    assert len(gate.requests) == 1


async def test_unresolved_user_keeps_the_body_for_investigation(db_session, use_gate):
    use_gate(gate_reply(200, "user_unresolved"))
    body = subscription_body()
    await GateForwardService(db_session).deliver(await _enqueue(db_session, body))
    assert (await _row(db_session)).raw_body == body


@pytest.mark.parametrize(
    "refusal",
    [
        gate_reply(400, "invalid"),
        gate_reply(403, "bad_ip"),
        gate_reply(403, "missing_cf"),
        gate_reply(200, "something_new"),
        httpx.Response(200, text="<html>not the gate</html>"),
        httpx.Response(302),
    ],
)
async def test_refusal_waits_until_it_is_released(db_session, use_gate, refusal):
    gate = use_gate(refusal, gate_reply(200, "processed"))
    body = subscription_body()
    service = GateForwardService(db_session)

    assert await service.deliver(await _enqueue(db_session, body)) == "blocked"
    await _make_due(db_session)
    result = await service.retry_due()
    assert result["attempted"] == 0
    assert result["blocked"] == 1
    assert len(gate.requests) == 1

    assert await service.release_blocked() == 1
    assert (await service.retry_due())["finished"] == 1
    assert gate.requests[1].content == body


async def test_claimed_row_is_not_sent_twice(db_session, use_gate):
    gate = use_gate(gate_reply(200, "processed"))
    service = GateForwardService(db_session)
    forward_id = await _enqueue(db_session, subscription_body())

    assert await service._claim(due_before=datetime.now(UTC), forward_id=forward_id) is not None
    assert await service.deliver(forward_id) is None
    assert (await service.retry_due())["attempted"] == 0
    assert gate.requests == []


async def test_nothing_is_sent_until_the_url_is_configured(db_session, use_gate, monkeypatch):
    gate = use_gate(gate_reply(200, "processed"))
    monkeypatch.setattr(settings, "mikveh_gate_webhook_url", "")
    service = GateForwardService(db_session)

    assert await service.deliver(await _enqueue(db_session, subscription_body())) is None
    result = await service.retry_due()
    assert result["status"] == "not_configured"
    assert result["pending"] == 1
    assert gate.requests == []

    monkeypatch.setattr(settings, "mikveh_gate_webhook_url", GATE_URL)
    assert (await service.retry_due())["finished"] == 1


async def test_balance_groupe_is_logged_as_itself(db_session, use_gate, caplog):
    caplog.set_level(logging.INFO)
    use_gate(gate_reply(200, "processed"))
    body = subscription_body(Groupe=BALANCE)

    assert await GateForwardService(db_session).deliver(await _enqueue(db_session, body)) == "processed"
    assert f"groupe={BALANCE}" in caplog.text
    assert SUBSCRIPTION not in caplog.text


async def test_logs_leave_out_identity_and_card_details(db_session, use_gate, caplog):
    caplog.set_level(logging.INFO)
    use_gate(gate_reply(200, "processed"))
    await GateForwardService(db_session).deliver(await _enqueue(db_session, subscription_body()))

    assert "transaction_id=123456" in caplog.text
    assert SUBSCRIPTION in caplog.text
    assert "http_status=200" in caplog.text
    assert "last_num=1234" in caplog.text
    assert "4580123412341234" not in caplog.text
    assert "9265933" not in caplog.text


def test_backoff_grows_to_one_hour():
    assert [backoff(n).total_seconds() for n in (1, 2, 3)] == [60, 120, 240]
    assert backoff(7).total_seconds() == 3600
    assert backoff(5000).total_seconds() == 3600
