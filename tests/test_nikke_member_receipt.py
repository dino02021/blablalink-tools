from collections import defaultdict

import pytest

from lib.cli import run_job
from lib.gui.dialogs import nikke_upload as helpers
from lib.jobs import nikke_pipeline as pipeline
from lib.jobs.common import JobResult
from lib.jobs.nikke_receipt import ALREADY_UPDATED, REBUILD_NEEDED, read_training_report_receipt


OK = "ok route=training items=2 processed=2 failed=0 scoreErrors=0 report_status=updated"


@pytest.mark.parametrize(("reply", "expected"), [
    (OK, ALREADY_UPDATED),
    (OK.replace("updated", "skipped"), REBUILD_NEEDED),
    (OK + " preload_ms=sheet:1 timings_ms=total:2", ALREADY_UPDATED),
])
def test_valid_ack(reply, expected):
    assert read_training_report_receipt(200, reply, 2) == expected


@pytest.mark.parametrize(("http", "reply", "count"), [
    (403, OK, 2), (200, "ok", 2), (200, "unauthorized", 2), (200, OK, 0), (200, OK, 1),
    (200, OK.replace("ok ", "partial "), 2),
    (200, OK.replace("processed=2", "processed=1"), 2),
    (200, OK.replace("scoreErrors=0", "scoreErrors=1"), 2),
    (200, OK.replace("failed=0", "failed=1"), 2),
    (200, OK.replace("training", "change_visibility"), 2),
    (200, OK.replace("updated", "error"), 2),
    (200, OK + " report_status=updated", 2),
    (200, OK + " failed", 2),
    (200, OK.replace("failed=0", "failed=-0"), 2),
])
def test_strict_receipt_rejects_unverified_attempts(http, reply, count):
    with pytest.raises(RuntimeError):
        read_training_report_receipt(http, reply, count)


def test_runtime_ack_opt_in_does_not_change_legacy(monkeypatch):
    payloads = []
    def send(_url, payload):
        payloads.append(payload)
        return 200, OK
    monkeypatch.setattr(helpers, "notify_web_app", send)
    monkeypatch.setattr(helpers, "log_msg", lambda *_: None)
    items = [{"ranges": ["B3"]}, {"ranges": ["C3"]}]
    assert helpers._notify_web_app_batch(items, spreadsheet_id="fixture") is None
    assert helpers._notify_web_app_batch(
        items, spreadsheet_id="fixture", require_training_report_receipt=True
    ) == ALREADY_UPDATED
    assert "include_training_report_receipt" not in payloads[0]
    assert payloads[1].pop("include_training_report_receipt") is True
    assert payloads[0] == payloads[1]


@pytest.mark.parametrize("guild", ["a", "b"])
@pytest.mark.parametrize(("case", "output"), [
    ("changed", ALREADY_UPDATED),
    ("unchanged", REBUILD_NEEDED),
    ("zero", None),
    ("missing status", None),
    ("failed report", None),
    ("wrong target", None),
    ("partial", None),
    ("bad member", None),
    ("skipped download", None),
])
def test_cli_proof_only_after_verified_single_member(guild, case, output, tmp_path, monkeypatch):
    target, account, member = f"sheet-{guild}", f"account-{guild}", "fixture-member"
    calls = defaultdict(list)
    dest = tmp_path / "output"
    dest.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(dest))
    monkeypatch.setattr(pipeline, "load_sheets", lambda: (
        [{"type": pipeline.CHAR_DETAILS_TYPE, "union_id": f"union-{g}", "sheet_id": f"sheet-{g}"} for g in "ab"], []
    ))
    monkeypatch.setattr(pipeline, "_load_union_account_map_from_env", lambda: [
        {"union_id": f"union-{g}", "username": f"account-{g}"} for g in "ab"
    ])
    monkeypatch.setattr(pipeline, "load_healthcheck_snapshot", lambda: object())
    monkeypatch.setattr(pipeline, "resolve_character_sheet_target", lambda union: (union.replace("union-", "sheet-"), "Fixture"))

    def download(**kw):
        calls["download"].append(kw)
        return JobResult(True, "", {"total_count": 1, "ok_count": 1,
                                    "failed_count": 0, "skipped_count": int(case == "skipped download")}, {
            "guild_id": f"union-{guild}", "files": ["fixture.json"],
            "expected_members": [{"member_id": "someone-else" if case == "bad member" else member}],
        })

    def upload(**kw):
        calls["upload"].append(kw)
        return JobResult(case != "failed report", "", {
            "total_count": 1, "ok_count": 0 if case == "zero" else 1,
            "failed_count": 1 if case == "partial" else 0,
        }, {
            "sheet_id": "other" if case == "wrong target" else target,
            "_member_report_state": None if case == "missing status" else (
                REBUILD_NEEDED if case == "unchanged" else ALREADY_UPDATED),
        })

    monkeypatch.setattr(pipeline, "run_nikke_batch_download", download)
    monkeypatch.setattr(pipeline, "run_nikke_upload", upload)
    status = run_job.main(["nikke-pipeline", "--scope", "all", "--member-id", member,
                          "--member-sheet-id", target, "--require-member-report-receipt"])
    assert dest.read_text() == (f"member_report_state={output}\n" if output else "")
    assert status == (0 if output else 1)
    assert [c["account"] for c in calls["download"]] == [account]
    assert len(calls["upload"]) == (0 if case in {"bad member", "skipped download"} else 1)
    if calls["upload"]:
        assert calls["upload"][0]["require_training_report_receipt"] is True
        assert calls["upload"][0]["sheet_id"] == target


def test_receipt_mode_without_known_sheet_fails_before_download(monkeypatch):
    monkeypatch.setattr(pipeline, "run_nikke_batch_download", lambda **kw: pytest.fail("unexpected live download"))
    assert not pipeline.run_nikke_pipeline("all", None, "fixture", require_training_report_receipt=True).ok
