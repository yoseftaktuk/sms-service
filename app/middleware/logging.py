"""Request/response logging for the achnasot-sync job."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

ACHNASOT_SYNC_PATH = "/api/v1/jobs/achnasot-sync"
_BODY_LOG_LIMIT = 2000


class AchnasotLoggingMiddleware:
    """Log achnasot-sync requests without consuming bodies on other routes."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != ACHNASOT_SYNC_PATH:
            await self.app(scope, receive, send)
            return

        body, disconnected = await _read_body(receive)
        headers = _headers(scope)
        method = scope.get("method", "")
        path = scope.get("path", "")
        logger.info(
            "achnasot-sync request method=%s path=%s authorization_present=%s body=%s",
            method,
            path,
            "authorization" in headers,
            _decode_body(body),
        )

        started = time.perf_counter()
        status_code = 0
        response_chunks: list[bytes] = []
        body_replayed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal body_replayed
            if disconnected:
                return {"type": "http.disconnect"}
            if not body_replayed:
                body_replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status") or 0)
            elif message["type"] == "http.response.body":
                chunk = message.get("body") or b""
                if chunk:
                    response_chunks.append(chunk)
            await send(message)

        try:
            await self.app(scope, replay_receive, send_wrapper)
        finally:
            duration_ms = int((time.perf_counter() - started) * 1000)
            response_body = b"".join(response_chunks)
            logger.info(
                "achnasot-sync response method=%s path=%s status=%s duration_ms=%s %s",
                method,
                path,
                status_code,
                duration_ms,
                _response_summary(response_body),
            )


async def _read_body(receive: Any) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b"".join(chunks), True
        if message["type"] != "http.request":
            continue
        chunks.append(message.get("body") or b"")
        if not message.get("more_body"):
            return b"".join(chunks), False


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for key, value in scope.get("headers") or []:
        decoded[key.decode("latin-1").lower()] = value.decode("latin-1")
    return decoded


def _decode_body(body: bytes) -> str:
    text = body.decode("utf-8", errors="ignore")
    if len(text) > _BODY_LOG_LIMIT:
        return text[:_BODY_LOG_LIMIT] + "...(truncated)"
    return text


def _response_summary(body: bytes) -> str:
    if not body:
        return "body="
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return f"body_len={len(body)}"
    if not isinstance(data, dict):
        return f"body_len={len(body)}"
    parts = [
        f"{key}={data[key]}"
        for key in ("status", "last_id", "fetched", "sent", "detail")
        if key in data
    ]
    return " ".join(parts) if parts else f"body_len={len(body)}"
