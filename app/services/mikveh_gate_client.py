"""HTTP client for the mikveh gate's Nedarim webhook."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from app.core.config import settings

_TIMEOUT_SECONDS = 15.0
_NGROK_DOMAINS = ("ngrok-free.dev", "ngrok-free.app", "ngrok.app", "ngrok.dev", "ngrok.io")


class GateUnreachableError(Exception):
    """The gate did not answer: timeout, DNS, TLS, or connection failure."""


@dataclass(frozen=True)
class GateResponse:
    http_status: int
    # Lowercased "code" and "status" fields from the JSON answer, most specific first.
    codes: tuple[str, ...]


def is_ngrok_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in _NGROK_DOMAINS)


async def post_to_gate(raw_body: bytes) -> GateResponse:
    """POST the original Nedarim bytes to the gate without parsing or rebuilding them."""
    url = settings.mikveh_gate_webhook_url.strip()
    headers = {"Content-Type": "application/json"}
    if is_ngrok_url(url):
        headers["ngrok-skip-browser-warning"] = "true"

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(url, content=raw_body, headers=headers)
    except httpx.HTTPError as exc:
        raise GateUnreachableError(type(exc).__name__) from exc

    return GateResponse(http_status=response.status_code, codes=_codes(response))


def _codes(response: httpx.Response) -> tuple[str, ...]:
    try:
        data = response.json()
    except ValueError:
        return ()
    if not isinstance(data, dict):
        return ()
    values = (data.get("code"), data.get("status"))
    return tuple(value.strip().lower() for value in values if isinstance(value, str) and value.strip())
