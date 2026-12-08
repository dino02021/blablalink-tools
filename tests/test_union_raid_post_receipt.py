"""Only a verified completion receipt from raid POST can replace legacy GET."""

import json

import pytest
import requests

from lib.gui.dialogs import union_raid_upload as dialog
from lib.jobs import union_raid_pipeline as pipeline
from lib.jobs.common import JobResult


@pytest.mark.parametrize(
    "modifications,has_receipt",
    [
        ({}, True),
        ({"ok": "true"}, False),
        ({"month": "2026/11"}, False),
        ({"member_count": True}, False),
        ({"member_count": 2}, False),
        ({"raid_plan_result": "ok"}, False),
        ({"raid_plan_result": "ok: wrote 0 raid plan rows"}, False),
        ({"raid_plan_result": "ok: wrote 32 raid plan rows\nother"}, False),
    ],
)
def test_post_receipt_is_explicit_and_exact(monkeypatch, modifications, has_receipt):
    payload = {
        "ok": True, "month": "2026/12", "member_count": 1, "updated_spreadsheets": [],
        "raid_plan_result": "ok: wrote 32 raid plan rows",
    }
    payload.update(modifications)

    class Reply:
        status_code = 200
        text = json.dumps(payload)

        def json(self):
            return payload

    monkeypatch.setattr(dialog, "UNION_WEB_APP_URL", "https://example.invalid")
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: Reply())
    receipt = {}
    ok, _message = dialog._notify_union_web_app(
        "2026/12", "plan-sheet", [{"member_name": "test"}], raid_plan_receipt=receipt
    )
    assert ok
    if has_receipt:
        assert receipt == {
            "sheet_id": "plan-sheet", "month": "2026/12", "result": "ok: wrote 32 raid plan rows",
        }
    else:
        assert not receipt


@pytest.mark.parametrize(
    "receipt,uses_get,web_ok",
    [
        ({"sheet_id": "plan-sheet", "month": "2026/12", "result": "ok: wrote 32 raid plan rows"}, False, True),
        ({"sheet_id": "other-sheet", "month": "2026/12", "result": "ok: wrote 32 raid plan rows"}, True, True),
        ({"sheet_id": "plan-sheet", "month": "2026/11", "result": "ok: wrote 32 raid plan rows"}, True, True),
        ({"sheet_id": "plan-sheet", "month": "2026/12", "result": "ok"}, True, True),
        (None, True, True),
        ({"sheet_id": "plan-sheet", "month": "2026/12", "result": "ok: wrote 32 raid plan rows"}, False, False),
    ],
)
def test_only_matching_completed_post_skips_legacy_get(monkeypatch, receipt, uses_get, web_ok):
    effects = []
    expected_result = "ok: wrote 32 raid plan rows"
    monkeypatch.setattr(pipeline, "_resolve_accounts", lambda *_: ["a"])
    monkeypatch.setattr(pipeline, "_resolve_account_union_meta", lambda *_: {})
    monkeypatch.setattr(
        pipeline, "run_union_raid_download",
        lambda **_: effects.append("download") or JobResult(ok=True, outputs={"data_path": "fixture.json"})
    )
    monkeypatch.setattr(
        pipeline, "run_union_raid_upload",
        lambda **_: effects.append("upload") or JobResult(
            ok=True, message="fake upload", stats={"partial": not web_ok, "web_ok": web_ok},
            outputs={"union_id": "u", "sheet_id": "damage-sheet", "raid_plan_receipt": receipt},
        ),
    )
    monkeypatch.setattr(pipeline, "resolve_character_sheet_target", lambda _: ("plan-sheet", "Plan"))
    monkeypatch.setattr(
        pipeline, "run_raid_plan_web_app",
        lambda sheet: effects.append("GET " + sheet) or JobResult(
            ok=True, message=expected_result,
            outputs={"sheet_id": sheet, "web_app_response": expected_result},
        ),
    )
    res = pipeline.run_union_raid_pipeline(mode="full", account="a", month="2026/12")
    assert effects == (["download", "upload", "GET plan-sheet"] if uses_get else ["download", "upload"])
    assert res.ok is web_ok
    if web_ok:
        assert res.outputs["results"][0]["raid_plan"] == {
            "ok": True, "message": expected_result, "stats": {},
            "outputs": {"sheet_id": "plan-sheet", "web_app_response": expected_result},
        }
    else:
        assert "raid_plan" not in res.outputs["results"][0]




def test_public_union_selector_refuses_ambiguous_mappings(monkeypatch):
    monkeypatch.setattr(
        pipeline, "_load_union_account_map_from_env",
        lambda: [
            {"union_id": "3097", "username": "private-login"},
            {"union_id": "5010", "username": "first"},
            {"union_id": "5010", "username": "second"},
        ],
    )
    assert pipeline._resolve_accounts("single", "union:3097") == ["private-login"]
    assert pipeline._resolve_accounts("single", "union:5010") == []
    assert pipeline._resolve_accounts("single", "union:unknown") == []
    assert pipeline._resolve_accounts("all", "") == ["private-login", "first", "second"]

def test_raid_timing_is_opt_in_numeric_only_and_does_not_change_receipt(monkeypatch):
    logs = []
    captured = {}
    response = {
        "ok": True,
        "month": "2026/12",
        "member_count": 1,
        "updated_spreadsheets": [],
        "raid_plan_result": "ok: wrote 32 raid plan rows",
        "raid_timings_ms": {"lock_ms": 18, "prepare_ms": 552, "unknown": "non-numeric",
                            "context_ms": True, "route_ms": 3_600_001},
    }

    class Reply:
        status_code = 200
        text = json.dumps(response)

        def json(self):
            return response

    def fake_post(url, **kwargs):
        captured.update(kwargs["json"])
        return Reply()

    monkeypatch.setenv("BLABLALINK_RAID_TIMINGS", "1")
    monkeypatch.setattr(dialog, "UNION_WEB_APP_URL", "https://example.invalid")
    monkeypatch.setattr(dialog, "log_msg", logs.append)
    monkeypatch.setattr(requests, "post", fake_post)
    receipt = {}
    ok, message = dialog._notify_union_web_app(
        "2026/12", "plan", [{"member_name": "test"}], raid_plan_receipt=receipt
    )
    assert ok and captured["include_raid_timings"] is True
    assert receipt["result"] == response["raid_plan_result"]
    assert "raid_timings_ms" not in message
    assert logs == ["raid_webapp_detail lock_ms=18 prepare_ms=552"]
