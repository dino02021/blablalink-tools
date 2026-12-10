# -*- coding: utf-8 -*-
"""背景子程序：讀取 payload 檔後通知 Apps Script Web App。"""

from __future__ import annotations

import datetime
import json
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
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


class _ObservedRedirect(urllib.request.HTTPRedirectHandler):
    """Measure the standard redirect decision without changing it."""

    def __init__(self, timing: dict) -> None:
        super().__init__()
        self.first_redirect_at: float | None = None
        self.timing = timing

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if result is not None:
            if self.first_redirect_at is None:
                self.first_redirect_at = time.perf_counter()
            self.timing["redirects"] += 1
        return result


class _ManagedTrainingRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dst = urlsplit(newurl)
        if (req.method != "POST" or code not in (302, 303) or dst.scheme != "https"
                or dst.netloc != "script.googleusercontent.com" or dst.path != "/macros/echo" or dst.fragment):
            return None
        return urllib.request.Request(newurl, method="GET")


def _send_once(url: str, payload: dict, timing: dict | None = None) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    redirect = _ObservedRedirect(timing) if timing is not None else None
    if "training_terminal" in payload:
        open_request = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ManagedTrainingRedirect()).open
    else:
        open_request = urllib.request.build_opener(redirect).open if redirect is not None else urllib.request.urlopen
    start = time.perf_counter() if timing is not None else 0.0
    with open_request(req, timeout=WEB_APP_NOTIFY_TIMEOUT_SECONDS) as resp:
        headers_at = time.perf_counter() if timing is not None else 0.0
        status = getattr(resp, "status", None) or resp.getcode()
        if redirect is not None:
            first = redirect.first_redirect_at if redirect.first_redirect_at is not None else headers_at
            timing["first_ms"] += (first - start) * 1000
            timing["follow_ms"] += (headers_at - first) * 1000
        try:
            body = resp.read().decode("utf-8", errors="replace")
        finally:
            if timing is not None:
                timing["body_ms"] += (time.perf_counter() - headers_at) * 1000
    return int(status), body


def notify_web_app(url: str, payload: dict) -> tuple[int, str]:
    target_url = str(url or "").strip()
    if not target_url:
        raise ValueError("missing web app url")

    profile = payload.get("kind") == "training" and payload.get("include_training_timings") is True
    timing = dict.fromkeys(("attempts", "redirects", "first_ms", "follow_ms", "body_ms", "retry_wait_ms"), 0) if profile else None
    start = time.perf_counter() if profile else 0.0
    try:
        return _notify(target_url, payload, timing)
    finally:
        if timing is not None:
            timing["total_ms"] = (time.perf_counter() - start) * 1000
            # Numeric fields only: no URLs, redirects, payloads, or reply body.
            try:
                print("training_webapp_transport " + " ".join(f"{key}={round(value)}" for key, value in timing.items()))
            except OSError:
                pass  # A closed log stream must not change the acknowledgment.


def _notify(target_url: str, payload: dict, timing: dict | None) -> tuple[int, str]:
    if "training_terminal" in payload:
        # Do not replay an unknown managed POST or write its response/body to logs.
        try:
            status, body = _send_once(target_url, payload, timing)
            if 200 <= status < 300 and _is_success_body(body):
                return status, body
        except Exception:
            pass
        raise RuntimeError("Managed training acknowledgement requires reconciliation")
    for attempt in range(1, WEB_APP_NOTIFY_ATTEMPTS + 1):
        try:
            if timing is None:
                status, body = _send_once(target_url, payload)
            else:
                timing["attempts"] += 1
                status, body = _send_once(target_url, payload, timing)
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
            start = time.perf_counter() if timing is not None else 0.0
            time.sleep(WEB_APP_NOTIFY_RETRY_DELAY_SECONDS * attempt)
            if timing is not None:
                timing["retry_wait_ms"] += (time.perf_counter() - start) * 1000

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
