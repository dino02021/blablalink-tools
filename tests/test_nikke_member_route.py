import asyncio
from types import SimpleNamespace

import pytest

from lib.cli import run_job
from lib.jobs import nikke_batch_download as batch
from lib.jobs import nikke_pipeline as pipeline
from lib.jobs.common import JobResult


@pytest.fixture
def runtime(monkeypatch):
    sheets = [
        {"type": pipeline.CHAR_DETAILS_TYPE, "union_id": "union-a", "sheet_id": "sheet-a"},
        {"type": pipeline.CHAR_DETAILS_TYPE, "union_id": "union-b", "sheet_id": "sheet-b"},
    ]
    accounts = [{"union_id": "union-a", "username": "account-a"}, {"union_id": "union-b", "username": "account-b"}]
    calls = []

    def download(**opts):
        calls.append(("download", opts))
        return JobResult(ok=True, message="", outputs={
            "guild_id": "union-b", "files": ["artifact.json"],
            "expected_members": [{"member_id": "member-1"}],
        })

    def upload(**opts):
        calls.append(("upload", opts))
        return JobResult(ok=True, message="", stats={"ok_count": 1, "total_count": 1})

    monkeypatch.setattr(pipeline, "load_sheets", lambda: (sheets, {}))
    monkeypatch.setattr(pipeline, "_load_union_account_map_from_env", lambda: accounts)
    monkeypatch.setattr(pipeline, "load_healthcheck_snapshot", lambda: object())
    monkeypatch.setattr(pipeline, "run_nikke_batch_download", download)
    monkeypatch.setattr(pipeline, "run_nikke_upload", upload)
    monkeypatch.setattr(pipeline, "resolve_character_sheet_target", lambda _union: ("sheet-b", "Union B"))
    return sheets, accounts, calls


def test_routed_cli_downloads_only_the_verified_alliance(runtime):
    _sheets, _accounts, calls = runtime
    exit_code = run_job.main(["nikke-pipeline", "--scope", "all", "--member-id", "member-1",
                              "--member-sheet-id", "sheet-b"])
    assert exit_code == 0
    assert [action for action, _opts in calls] == ["download", "upload"]
    assert calls[0][1]["account"] == calls[1][1]["account"] == "account-b"
    assert calls[0][1]["expected_member_route"] == ("union-b", "sheet-b")
    assert calls[1][1]["sheet_id"] == "sheet-b"


@pytest.mark.parametrize("error", ["unknown", "duplicate sheet", "union alias", "account duplicate", "account shared", "caller override", "missing member"])
def test_invalid_member_route_does_not_download(runtime, error):
    sheets, accounts, calls = runtime
    sheet, account, member = "sheet-b", None, "member-1"
    if error == "unknown":
        sheet = "unknown"
    elif error == "duplicate sheet":
        sheets.append({**sheets[1], "union_id": "union-else"})
    elif error == "union alias":
        sheets.append({**sheets[1], "sheet_id": "sheet-else"})
    elif error == "account duplicate":
        accounts.append({**accounts[1]})
    elif error == "account shared":
        accounts[0]["username"] = accounts[1]["username"]
    elif error == "caller override":
        account = "account-a"
    elif error == "missing member":
        member = None
    result = pipeline.run_nikke_pipeline("all", account, member, target_member_sheet_id=sheet)
    assert not result.ok and not calls


@pytest.mark.parametrize("override", [
    {"guild_id": "union-a"},
    {"files": []},
    {"expected_members": [{"member_id": "somebody-else"}]},
    {"expected_members": [{"member_id": "member-1"}, {"member_id": "member-1"}]},
])
def test_routed_download_mismatch_never_uploads(monkeypatch, runtime, override):
    _sheets, _accounts, calls = runtime
    def invalid(**opts):
        calls.append(("download", opts))
        return JobResult(ok=True, message="", outputs={
            "guild_id": "union-b", "files": ["artifact.json"], "expected_members": [{"member_id": "member-1"}], **override
        })
    monkeypatch.setattr(pipeline, "run_nikke_batch_download", invalid)
    result = pipeline.run_nikke_pipeline("all", None, "member-1", target_member_sheet_id="sheet-b")
    assert not result.ok
    assert [stage for stage, _ in calls] == ["download"]


@pytest.mark.parametrize("removed", [False, True])
def test_routed_sheet_mapping_change_never_uploads(monkeypatch, runtime, removed):
    _sheets, _accounts, calls = runtime
    def resolve(_union):
        if removed:
            raise ValueError("mapping removed")
        return "other-sheet", "Other"
    monkeypatch.setattr(pipeline, "resolve_character_sheet_target", resolve)
    result = pipeline.run_nikke_pipeline("all", None, "member-1", target_member_sheet_id="sheet-b")
    assert not result.ok
    assert [stage for stage, _ in calls] == ["download"]


def test_missing_spreadsheet_route_preserves_legacy_account_scan(runtime):
    _sheets, _accounts, calls = runtime
    assert pipeline.run_nikke_pipeline("all", None, "member-1").ok
    downloads = [opts for stage, opts in calls if stage == "download"]
    assert [opts["account"] for opts in downloads] == ["account-a", "account-b"]
    assert all("expected_member_route" not in opts for opts in downloads)


def test_live_union_mismatch_fails_before_sheet_or_roster(monkeypatch):
    async def union(_):
        return "wrong-union", "", "area"

    def forbidden(*args, **kwargs):
        pytest.fail("No other read may run after live union mismatch")

    monkeypatch.setattr(batch, "fetch_union_info", union)
    monkeypatch.setattr(batch, "get_gspread_client", forbidden)
    monkeypatch.setattr(batch, "fetch_guild_members", forbidden)
    with pytest.raises(ValueError, match="Live alliance"):
        asyncio.run(batch._batch_download_with_ctx(
            SimpleNamespace(), [], {}, object(), target_member_id="member-1",
            expected_member_route=("union-b", "sheet-b"),
        ))


def test_changed_alliance_is_rejected_before_upload_reads(monkeypatch):
    from lib.jobs import nikke_upload as upload

    monkeypatch.setattr(upload, "resolve_character_sheet_for_account",
                        lambda *args, **kwargs: ("union-new", "sheet-b", "Union B"))
    monkeypatch.setattr(upload, "_resolve_files",
                        lambda *args, **kwargs: pytest.fail("must not open upload files"))
    result = upload.run_nikke_upload("account-b", sheet_id="sheet-b", expected_union_id="union-b")
    assert not result.ok
    assert "alliance changed" in result.message


def test_scoped_browser_reuses_process_but_not_context_or_session(monkeypatch):
    import playwright.async_api
    from lib.jobs.session_runtime import reuse_browser_for_operation, run_with_operation_browser

    events = []
    contexts = []

    class Context:
        async def close(self):
            events.append("close-context")

    class Browser:
        def is_connected(self):
            return True

        async def new_context(self, *, storage_state):
            events.append(("new-context", storage_state))
            context = Context()
            contexts.append(context)
            return context

        async def close(self):
            events.append("close-browser")

    async def launch(*, headless):
        assert headless
        events.append("launch")
        return Browser()

    async def stop():
        events.append("stop")

    async def start():
        return SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=stop)

    async def inspect(context):
        return context

    def fallback():
        return "legacy"

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: SimpleNamespace(start=start))
    state1, state2 = {"cookies": ["test-A"]}, {"cookies": ["test-B"]}
    with reuse_browser_for_operation():
        first = run_with_operation_browser(state1, inspect, fallback=fallback)
        second = run_with_operation_browser(state2, inspect, fallback=fallback)
        assert first is not second
        assert contexts == [first, second]
    assert events == ["launch", ("new-context", state1), "close-context",
                      ("new-context", state2), "close-context", "close-browser", "stop"]
    assert run_with_operation_browser(state2, inspect, fallback=fallback) == "legacy"
