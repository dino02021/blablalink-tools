# -*- coding: utf-8 -*-
"""背景子程序：讀取 payload 檔後通知 Apps Script Web App。"""

from __future__ import annotations

import datetime
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from .log_redaction import redact_sensitive_data
except ImportError:
    from log_redaction import redact_sensitive_data


WEB_APP_NOTIFY_ATTEMPTS = 3
WEB_APP_NOTIFY_TIMEOUT_SECONDS = 120
WEB_APP_NOTIFY_RETRY_DELAY_SECONDS = 2


class WebAppResponseError(RuntimeError):
    """The Web App responded, but did not acknowledge the update."""


def _log(message: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [webapp_notify_worker] {redact_sensitive_data(message)}"
    try:
        project_root = Path(__file__).resolve().parent.parent
        log_dir = project_root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "blablalinkTool.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _load_payload(payload_path: Path) -> tuple[str, dict]:
    raw = json.loads(payload_path.read_text(encoding="utf-8"))
    url = str(raw.get("url") or "").strip()
    payload = raw.get("payload") or {}
    kind = str(raw.get("kind") or "").strip()
    if kind:
        payload["kind"] = kind
    return url, payload


def _is_success_body(body: str) -> bool:
    normalized = str(body or "").strip().lower()
    return normalized == "ok" or normalized.startswith("ok ")


def _is_retryable_http_status(status: int) -> bool:
    return status in {408, 429} or status >= 500


def _send_once(url: str, payload: dict) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=WEB_APP_NOTIFY_TIMEOUT_SECONDS) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        body = resp.read().decode("utf-8", errors="replace")
    return int(status), body


def notify_web_app(url: str, payload: dict) -> tuple[int, str]:
    target_url = str(url or "").strip()
    if not target_url:
        raise ValueError("missing web app url")

    for attempt in range(1, WEB_APP_NOTIFY_ATTEMPTS + 1):
        try:
            status, body = _send_once(target_url, payload)
            if status < 200 or status >= 300:
                raise RuntimeError(f"unexpected HTTP status: {status}")
            if not _is_success_body(body):
                _log(f"response rejected attempt={attempt} status={status} body={body}")
                raise WebAppResponseError(f"unexpected Web App response: {body}")
            _log(f"success attempt={attempt} status={status} body={body}")
            return status, body
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            _log(f"http_error attempt={attempt} status={exc.code} body={body}")
            if not _is_retryable_http_status(exc.code):
                raise
        except WebAppResponseError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log(f"exception attempt={attempt}: {exc}")

        if attempt < WEB_APP_NOTIFY_ATTEMPTS:
            time.sleep(WEB_APP_NOTIFY_RETRY_DELAY_SECONDS * attempt)

    raise RuntimeError(f"Web App notification failed after {WEB_APP_NOTIFY_ATTEMPTS} attempts")


def main() -> int:
    if len(sys.argv) < 2:
        _log("missing payload path")
        return 1

    payload_path = Path(sys.argv[1]).resolve()
    if not payload_path.exists():
        _log(f"payload not found: {payload_path}")
        return 1

    try:
        url, payload = _load_payload(payload_path)
        if not url:
            _log("missing web app url")
            return 1

        notify_web_app(url, payload)
        return 0
    except Exception as exc:  # noqa: BLE001
        _log(f"failure: {exc}")
        return 1
    finally:
        try:
            payload_path.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
