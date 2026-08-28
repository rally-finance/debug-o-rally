from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any


class WebhookPayloadError(ValueError):
    """Raised when a webhook payload is malformed."""


class WebhookVerificationError(ValueError):
    """Raised when a webhook cannot be authenticated."""


def verify_linear_signature(raw_body: bytes, signature: str | None, secret: str) -> None:
    if not secret:
        raise RuntimeError("LINEAR_WEBHOOK_SECRET is not configured")

    provided = (signature or "").strip().lower()
    if len(provided) != 64:
        raise WebhookVerificationError("invalid webhook signature")
    try:
        bytes.fromhex(provided)
    except ValueError as exc:
        raise WebhookVerificationError("invalid webhook signature") from exc

    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, provided):
        raise WebhookVerificationError("invalid webhook signature")


def parse_json_object(raw_body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WebhookPayloadError("request body must be valid JSON") from exc

    if not isinstance(payload, dict):
        raise WebhookPayloadError("request body must be a JSON object")
    return payload


def verify_linear_timestamp(
    payload: dict[str, Any],
    *,
    tolerance_seconds: int,
    now_ms: int | None = None,
) -> None:
    timestamp = payload.get("webhookTimestamp")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        raise WebhookVerificationError("invalid webhook timestamp")

    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(current_ms - timestamp) > tolerance_seconds * 1000:
        raise WebhookVerificationError("stale webhook timestamp")
