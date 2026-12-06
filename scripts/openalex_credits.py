"""Show today's OpenAlex credit budget from the `/rate-limit` endpoint (free request, no search credits).

Usage (from repo root, inside the venv):
    python scripts/openalex_credits.py

The response's `api_key` field (a masked fragment of the key) is removed before anything is printed,
and the key itself is sent only in the Authorization header.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from backend.config import ConfigError, load_settings  # noqa: E402

RATE_LIMIT_URL = "https://api.openalex.org/rate-limit"
DROP_FIELDS = ("api_key", "key", "email")  # never printed, not even masked


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in DROP_FIELDS}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def rate_limit_summary(api_key: str, transport: Optional[httpx.BaseTransport] = None) -> Dict[str, Any]:
    """The /rate-limit JSON without any key field. Raises RuntimeError with a key-free message on failure."""
    try:
        with httpx.Client(transport=transport, timeout=20, headers={"Authorization": f"Bearer {api_key}"}) as client:
            resp = client.get(RATE_LIMIT_URL)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"request failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise RuntimeError(f"OpenAlex returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError("OpenAlex returned invalid JSON") from None
    return _scrub(data) if isinstance(data, dict) else {}


def main() -> int:
    try:
        settings = load_settings(strict=False)
    except ConfigError as exc:
        print(exc)
        return 1
    if not settings.openalex_key():
        print("OPENALEX_API_KEY is missing in .env")
        return 1
    try:
        data = rate_limit_summary(settings.openalex_key() or "")
    except RuntimeError as exc:
        print(f"FAILED: {exc}")
        return 1
    limits = data.get("rate_limit", {})
    print(f"credits used today: {limits.get('credits_used')} / {limits.get('credits_limit')}"
          f" (remaining {limits.get('credits_remaining')}), resets at {limits.get('resets_at')}")
    print("credit costs:", json.dumps(limits.get("credit_costs"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
