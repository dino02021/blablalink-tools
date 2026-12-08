"""Verify all-scope sync reuses the operation without mixing its accounts."""
from contextlib import contextmanager

from lib.jobs import sync_upload
from lib.jobs.common import JobResult


def test_reuse_scopes_wrap_all_accounts_in_order_and_not_single(monkeypatch):
    events = []

    @contextmanager
    def mark(name):
        events.append(("open", name))
        try:
            yield
        finally:
            events.append(("close", name))

    def one(account, worksheet_name):
        events.append(("account", account, worksheet_name))
        if account == "first":
            return JobResult(ok=False, message="找不到聯盟資訊")
        return JobResult(ok=True, stats={"updated_count": 32, "total_count": 32}, outputs={"union_id": "99"})

    monkeypatch.setattr(sync_upload, "reuse_browser_for_operation", lambda: mark("browser"))
    monkeypatch.setattr(sync_upload, "reuse_gspread_client_for_operation", lambda: mark("sheets"))
    monkeypatch.setattr(sync_upload, "_resolve_accounts", lambda scope, account: ["first", "second"] if scope == "all" else [account])
    monkeypatch.setattr(sync_upload, "_run_sync_upload_single", one)

    result = sync_upload.run_sync_upload(scope="all", worksheet_name="fixture")
    assert result.stats["ok_count"] == result.stats["skipped_count"] == 1
    assert result.stats["updated_count"] == 32
    assert events == [
        ("open", "browser"), ("open", "sheets"),
        ("account", "first", "fixture"), ("account", "second", "fixture"),
        ("close", "sheets"), ("close", "browser"),
    ]

    events.clear()
    result = sync_upload.run_sync_upload(scope="single", account="second", worksheet_name="fixture")
    assert result.ok
    assert events == [("account", "second", "fixture")]




def test_direct_uses_only_complete_expected_roster_and_falls_back(monkeypatch):
    calls = []
    roster = [{"member_id": str(i + 1), "nickname": f"m{i}", "synchro_level": 700} for i in range(32)]
    monkeypatch.setenv("BLABLALINK_SYNC_DIRECT_REQUEST", "1")
    monkeypatch.setattr(sync_upload, "_load_union_account_map_from_env", lambda: [
        {"username": "first", "union_id": "42"},
    ])
    monkeypatch.setattr(sync_upload, "_prepare_sync_browser_fallback", lambda: calls.append("install"))
    monkeypatch.setattr(sync_upload, "run_with_operation_browser", lambda *a, **k: (calls.append("browser"), ("42", roster))[1])

    monkeypatch.setattr(sync_upload, "run_request_in_operation", lambda *a: ("42", roster))
    assert sync_upload._fetch_sync_roster({}, "first") == ("42", roster)
    assert calls == []

    incompatible = [
        ("999", roster),
        ("42", roster[:-1]),
        ("42", roster[:-1] + [roster[0]]),
        ("42", roster[:-1] + [{"member_id": "", "nickname": "blank", "synchro_level": 700}]),
    ]
    for result in incompatible:
        monkeypatch.setattr(sync_upload, "run_request_in_operation", lambda *a: result)
        assert sync_upload._fetch_sync_roster({}, "first") == ("42", roster)
    assert calls == ["install", "browser"] * len(incompatible)
