"""A fake mikveh gate that records the real HTTP requests sent to it."""

import json
from collections.abc import Callable

import httpx

GATE_URL = "https://gate.example/api/payments/nedarim/webhook"
SUBSCRIPTION = "מנוי מקווה חודש"
BALANCE = "ערך צבור למקווה"

_RealAsyncClient = httpx.AsyncClient


class FakeGate:
    """Answers with each reply in turn, repeating the last one."""

    def __init__(self, *replies: httpx.Response | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply.status_code, content=reply.content)

    def client_factory(self) -> Callable[..., httpx.AsyncClient]:
        def build(**kwargs) -> httpx.AsyncClient:
            return _RealAsyncClient(transport=httpx.MockTransport(self._handle), **kwargs)

        return build


def gate_reply(http_status: int, code: str) -> httpx.Response:
    """The gate's real shape: the outcome is in code, status is only ok or error."""
    body = {"status": "ok" if http_status == 200 else "error", "code": code, "message": "m"}
    return httpx.Response(http_status, json=body)


def subscription_body(transaction_id: str = "123456", **overrides) -> bytes:
    payload = {
        "TransactionId": transaction_id,
        "Zeout": "9265933",
        "Amount": "300",
        "Currency": "1",
        "Groupe": SUBSCRIPTION,
        "LastNum": "4580123412341234",
        "SomeFutureField": {"nested": [1, 2.50, None]},
    }
    payload.update(overrides)
    # Unusual spacing proves the body is not parsed and rebuilt on the way.
    return json.dumps(payload, ensure_ascii=False, separators=(" ,  ", " : ")).encode("utf-8")
