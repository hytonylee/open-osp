"""
Optional OSCAR REST client. Paths vary by OSCAR build; configure OSCAR_REST_PATH.

Typical JAX-RS applications are mounted under /oscar/ws or /oscar/rs — set env to match your tree.
"""

import os
from typing import Any

import httpx

DEFAULT_TIMEOUT = 10.0


def _base() -> str:
    return os.environ.get("OSCAR_INTERNAL_BASE", "http://oscar:8080/oscar").rstrip("/")


def _auth() -> tuple[str, str] | None:
    user = os.environ.get("OSCAR_WS_USERNAME", "").strip()
    pw = os.environ.get("OSCAR_WS_PASSWORD", "").strip()
    if user and pw:
        return (user, pw)
    return None


def _rest_path() -> str:
    return os.environ.get("OSCAR_REST_PATH", "/ws").strip() or "/ws"


async def probe_rest() -> dict[str, Any]:
    """
    Lightweight connectivity check. Adjust OSCAR_REST_PROBE_PATH if your deployment exposes a health route.
    """
    probe = os.environ.get("OSCAR_REST_PROBE_PATH", "").strip()
    if not probe:
        return {
            "ok": False,
            "skipped": True,
            "message": "Set OSCAR_REST_PROBE_PATH to a GET endpoint to verify REST (e.g. /ws/.../version).",
        }
    url = f"{_base()}{probe}"
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            r = await client.get(url, auth=_auth())
            return {
                "ok": r.status_code < 400,
                "status_code": r.status_code,
                "url": url,
            }
    except Exception as e:
        return {"ok": False, "error": str(e), "url": url}
