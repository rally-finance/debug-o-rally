from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv


APP_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    load_dotenv(APP_ROOT / ".env")
    args = _parse_args()
    secret = os.getenv("LINEAR_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise SystemExit("LINEAR_WEBHOOK_SECRET must be set in the environment or .env")

    payload_path = Path(args.payload).expanduser().resolve()
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit("Sample payload must contain a JSON object")

    timestamp_ms = int(time.time() * 1000)
    payload["webhookTimestamp"] = timestamp_ms
    payload["createdAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    request = urllib.request.Request(
        args.url,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Linear-Delivery": str(uuid.uuid4()),
            "Linear-Event": str(payload.get("type", "Issue")),
            "Linear-Signature": signature,
            "Linear-Timestamp": str(timestamp_ms),
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            print(response.read().decode("utf-8"))
            return 0
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Webhook request failed with HTTP {exc.code}: {detail}") from exc


def _parse_args() -> argparse.Namespace:
    default_port = os.getenv("PORT", "8787")
    parser = argparse.ArgumentParser(description="Send a freshly timestamped, signed sample Linear webhook.")
    parser.add_argument(
        "--url",
        default=f"http://127.0.0.1:{default_port}/linear-webhook",
        help="Debug-o-Rally webhook URL",
    )
    parser.add_argument(
        "--payload",
        default=str(APP_ROOT / "samples" / "linear-webhook.json"),
        help="Path to a sample Linear webhook JSON object",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(main())
