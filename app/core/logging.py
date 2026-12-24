"""Configure application logging so INFO records reach Cloud Run stderr."""

from __future__ import annotations

import logging
import sys

_CONFIGURED = False
_HANDLER_NAME = "app-stderr"


def configure_logging() -> None:
    """Send `app.*` INFO logs to stderr without changing uvicorn's config."""
    global _CONFIGURED
    if _CONFIGURED:
        return

    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    # Keep propagate=True so pytest caplog still sees records on the root logger.

    if not any(getattr(handler, "name", None) == _HANDLER_NAME for handler in app_logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.name = _HANDLER_NAME
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        app_logger.addHandler(handler)

    _CONFIGURED = True
