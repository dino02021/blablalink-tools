import json
import sys
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from lib import webapp_notify_worker
from lib.gui.dialogs import nikke_upload as upload_helpers


def test_worker_log_redacts_sensitive_values(tmp_path, monkeypatch):
    fake_module = tmp_path / "lib" / "webapp_notify_worker.py"
    fake_module.parent.mkdir(parents=True)
    fake_module.write_text("", encoding="utf-8")
    monkeypatch.setattr(webapp_notify_worker, "__file__", str(fake_module))

    webapp_notify_worker._log(
        "username=user@example.com password=plain-secret cookie=session-value"
    )

    content = (tmp_path / "logs" / "blablalinkTool.log").read_text(encoding="utf-8")
    assert "user@example.com" not in content
    assert "plain-secret" not in content
    assert "session-value" not in content
    assert content.count("<redacted>") == 3


class _Response:
    def __init__(self, status, body):
        self.status = status
        self._body = body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def getcode(self):
        return self.status

    def read(self):
        return self._body


def test_worker_retries_transient_failure_and_accepts_success_response(tmp_path, monkeypatch):
    payload_path = tmp_path / "notify.json"
    payload_path.write_text(
        json.dumps({"url": "https://example.test/exec", "payload": {"items": []}}),
        encoding="utf-8",
    )
    calls = []

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        if len(calls) < 3:
            raise urllib.error.URLError("temporary failure")
        return _Response(200, "ok route=training items=1 processed=1 failed=0")

    monkeypatch.setattr(webapp_notify_worker.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(webapp_notify_worker.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(sys, "argv", ["webapp_notify_worker", str(payload_path)])

    assert webapp_notify_worker.main() == 0
    assert len(calls) == 3
    assert calls[0][1] == webapp_notify_worker.WEB_APP_NOTIFY_TIMEOUT_SECONDS
    assert not payload_path.exists()


def test_worker_rejects_non_success_web_app_body(tmp_path, monkeypatch):
    payload_path = tmp_path / "notify.json"
    payload_path.write_text(
        json.dumps({"url": "https://example.test/exec", "payload": {"items": []}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        webapp_notify_worker.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(200, "bad_request"),
    )
    monkeypatch.setattr(sys, "argv", ["webapp_notify_worker", str(payload_path)])

    assert webapp_notify_worker.main() == 1
    assert not payload_path.exists()


def test_notify_web_app_batch_waits_for_worker_and_reports_success(monkeypatch):
    monkeypatch.setattr(upload_helpers, "WEB_APP_URL", "https://example.test/exec")
    calls = []

    def fake_notify(url, payload):
        calls.append((url, payload))
        return 200, "ok route=training items=1 processed=1 failed=0"

    monkeypatch.setattr(upload_helpers, "notify_web_app", fake_notify)

    upload_helpers._notify_web_app_batch(
        [{"sheet_name": "角色練度_電擊", "ranges": ["B3:B3"]}],
        spreadsheet_id="sheet-1",
    )

    assert len(calls) == 1
    assert calls[0][0] == "https://example.test/exec"
    assert calls[0][1]["spreadsheet_id"] == "sheet-1"
    assert calls[0][1]["kind"] == "training"


def test_notify_web_app_batch_surfaces_worker_failure(monkeypatch):
    monkeypatch.setattr(upload_helpers, "WEB_APP_URL", "https://example.test/exec")

    def fake_notify(url, payload):
        raise RuntimeError("notification failed")

    monkeypatch.setattr(upload_helpers, "notify_web_app", fake_notify)

    with pytest.raises(RuntimeError, match="notification failed"):
        upload_helpers._notify_web_app_batch(
            [{"sheet_name": "角色練度_電擊", "ranges": ["B3:B3"]}],
            spreadsheet_id="sheet-1",
        )


def test_notify_web_app_batch_rejects_missing_url(monkeypatch):
    monkeypatch.setattr(upload_helpers, "WEB_APP_URL", "")

    with pytest.raises(RuntimeError, match="Web App URL"):
        upload_helpers._notify_web_app_batch(
            [{"sheet_name": "角色練度_電擊", "ranges": ["B3:B3"]}],
            spreadsheet_id="sheet-1",
        )


def test_notify_web_app_batch_profiles_training_without_changing_saved_receipt(monkeypatch):
    monkeypatch.setenv("BLABLALINK_NIKKE_PHASE_LOG", "1")
    monkeypatch.setattr(upload_helpers, "WEB_APP_URL", "https://example.test/exec")
    logs, calls = [], []
    summary = "ok route=training items=1 processed=1 failed=0"
    timing = "lock:1,context:2,preload:3,redflag:4,score:5,flush:6,visibility:7,report:8,total:40"

    def fake_notify(url, payload):
        calls.append(payload)
        return 200, summary + " timings_ms=" + timing

    monkeypatch.setattr(upload_helpers, "log_msg", logs.append)
    monkeypatch.setattr(upload_helpers, "notify_web_app", fake_notify)
    items = [{"sheet_name": "fixture", "ranges": ["B3"]}]
    upload_helpers._notify_web_app_batch(items, spreadsheet_id="sheet-1")
    assert calls[0]["include_training_timings"] is True
    assert logs[0] == "training_webapp_timing_ms " + timing
    assert logs[1].endswith("response=" + summary)

    upload_helpers._notify_web_app_batch(items, kind="change_visibility", spreadsheet_id="sheet-1")
    assert "include_training_timings" not in calls[1]
    assert len(logs) == 3


def test_notify_training_preload_breakdown_is_logged_separately(monkeypatch):
    monkeypatch.setenv("BLABLALINK_NIKKE_PHASE_LOG", "1")
    monkeypatch.setattr(upload_helpers, "WEB_APP_URL", "https://example.test/exec")
    logs = []
    full = "lock:1,context:2,preload:3,redflag:4,score:5,flush:6,visibility:7,report:8,total:40"
    detail = "cf:1,score:2,result:3,nickname:4,sheet:5,headers:6,roster:7"
    base = "ok route=training " + "x" * 350
    monkeypatch.setattr(upload_helpers, "log_msg", logs.append)
    monkeypatch.setattr(upload_helpers, "notify_web_app", lambda *_: (
        200, base + " preload_ms=" + detail + " timings_ms=" + full
    ))
    upload_helpers._notify_web_app_batch([{"ranges": ["B3"]}], spreadsheet_id="sheet-1")
    assert logs[0] == "training_webapp_timing_ms " + full
    assert logs[1] == "training_webapp_preload_ms " + detail
    assert logs[2].endswith("response=" + base[:300])


@pytest.mark.parametrize("retry_count", [0, 1])
def test_profiled_transport_keeps_redirect_method_and_retry_policy(monkeypatch, capsys, retry_count):
    seen, sleeps = [], []
    monkeypatch.setattr(webapp_notify_worker, "_log", lambda *args: None)
    monkeypatch.setattr(webapp_notify_worker.time, "sleep", sleeps.append)

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            count = sum(event[0] == "POST" for event in seen)
            seen.append(("POST", self.rfile.read(int(self.headers["Content-Length"]))))
            if count < retry_count:
                self.send_response(429)
            else:
                self.send_response(302)
                self.send_header("Location", "/sensitive-receipt-url")
            self.end_headers()

        def do_GET(self):
            seen.append(("GET", self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok private-body")

    payload = {"kind": "training", "include_training_timings": True, "items": ["private-payload"]}
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/private-post"
            result = webapp_notify_worker.notify_web_app(url, payload)
        finally:
            server.shutdown()
            thread.join()

    assert result == (200, "ok private-body")
    assert seen == [("POST", json.dumps(payload).encode())] * (retry_count + 1) + [("GET", "/sensitive-receipt-url")]
    assert sleeps == [webapp_notify_worker.WEB_APP_NOTIFY_RETRY_DELAY_SECONDS] * retry_count
    line = capsys.readouterr().out.strip()
    assert line.startswith("training_webapp_transport ")
    numbers = dict(s.split("=") for s in line.split()[1:])
    assert set(numbers) == {"attempts", "redirects", "first_ms", "follow_ms", "body_ms", "retry_wait_ms", "total_ms"}
    assert all(x.isdigit() for x in numbers.values())
    assert int(numbers["attempts"]) == retry_count + 1
    assert numbers["redirects"] == "1"
