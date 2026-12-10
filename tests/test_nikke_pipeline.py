# -*- coding: utf-8 -*-

from lib.jobs import nikke_pipeline
from lib.jobs.common import JobResult
from types import SimpleNamespace


def test_all_scope_continues_but_fails_when_account_cannot_resolve(monkeypatch):
    calls = []

    monkeypatch.setattr(
        nikke_pipeline,
        "_resolve_accounts",
        lambda scope, account: ["bad@example.com", "good@example.com"],
    )

    snapshot = SimpleNamespace(function_id_targets={"1001": [70005, None, None]})
    reads = []
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: reads.append(True) or snapshot)

    def fake_download(account=None, healthcheck_snapshot=None):
        assert healthcheck_snapshot is snapshot
        calls.append(("download", account, healthcheck_snapshot.function_id_targets))
        if account == "bad@example.com":
            return JobResult(ok=False, message="找不到聯盟資訊")
        return JobResult(
            ok=True,
            message="download ok",
            outputs={"guild_id": "3097", "files": ["member.json"]},
        )

    def fake_upload(account=None, files=None, sheet_id=None, healthcheck_snapshot=None, expected_members=None):
        assert healthcheck_snapshot is snapshot
        calls.append(("upload", account, list(files or []), sheet_id))
        return JobResult(
            ok=False,
            message="upload partial",
            stats={"ok_count": 31, "total_count": 32, "failed_count": 1},
            outputs={"failed_files": [{"file": "member.json", "nickname": "member", "message": "找不到成員列或角色欄位"}]},
        )

    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", fake_download)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", fake_upload)
    monkeypatch.setattr(
        nikke_pipeline,
        "resolve_character_sheet_target",
        lambda guild_id: ("sheet-id", "月下"),
    )

    result = nikke_pipeline.run_nikke_pipeline(scope="all")

    assert result.ok is False
    assert result.stats == {
        "scope": "all",
        "total": 2,
        "ok_count": 0,
        "skipped_count": 0,
        "failed_count": 2,
        "upload_ok_count": 31,
        "upload_total_count": 32,
        "download_warning_count": 0,
        "download_failed_member_count": 0,
    }
    assert result.message == "\n".join(
        [
            "上傳妮姬資料完成 (31/32)",
            "月下 (3097): 31/32",
            "失敗:",
            "- - / bad@example.com: 找不到聯盟資訊",
            "- 月下 (3097) / good@example.com / member.json: 找不到成員列或角色欄位",
        ]
    )
    assert result.outputs["unions"] == [
        {"account": "good@example.com", "union_id": "3097", "sheet_name": "月下", "ok_count": 31, "total_count": 32,
         "download_failed_count": 0, "skipped_count": 0}
    ]
    assert result.outputs["failures"] == [
        {
            "account": "bad@example.com",
            "stage": "download",
            "message": "找不到聯盟資訊",
        },
        {
            "account": "good@example.com",
            "stage": "upload",
            "union_id": "3097",
            "sheet_name": "月下",
            "file": "member.json",
            "nickname": "member",
            "message": "找不到成員列或角色欄位",
        },
    ]
    assert result.outputs["skipped"] == []
    assert result.outputs["_summary_only"] is True
    assert calls == [
        ("download", "bad@example.com", {"1001": [70005, None, None]}),
        ("download", "good@example.com", {"1001": [70005, None, None]}),
        ("upload", "good@example.com", ["member.json"], "sheet-id"),
    ]
    assert len(reads) == 1


def test_unreadable_source_stops_before_any_download(monkeypatch):
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *args: ["account"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: (_ for _ in ()).throw(ValueError("sheet unavailable")))
    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not download")))
    result = nikke_pipeline.run_nikke_pipeline()
    assert not result.ok
    assert "sheet unavailable" in result.message


def test_unmapped_union_is_skipped_without_upload(monkeypatch):
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *args: ["account"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: object())
    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", lambda **kwargs: JobResult(
        ok=False, message="missing target", outputs={"guild_id": "3097", "skip_reason": "missing target"},
    ))
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not upload")))
    result = nikke_pipeline.run_nikke_pipeline(scope="all")
    assert result.ok
    assert result.stats["skipped_count"] == 1
    assert result.outputs["skipped"] == [{"account": "account", "union_id": "3097", "message": "missing target"}]


def test_partial_downloads_upload_successful_members_and_keep_original_totals(monkeypatch):
    calls = []
    manifest = [{"nickname": "good", "member_id": "id1", "expected_name_codes": ["1001"]}]
    failed = [{"nickname": "missing", "member_id": "id2", "message": "download failed"}]
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *args: ["partial", "complete"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: object())
    monkeypatch.setattr(nikke_pipeline, "resolve_character_sheet_target", lambda _: ("sheet", "月下"))

    def download(account=None, **kwargs):
        calls.append(("download", account))
        is_complete = account == "complete"
        return JobResult(ok=is_complete, message="download ok" if is_complete else "下載失敗：missing",
            stats={"ok_count": 1, "total_count": 1 if is_complete else 3,
                   "failed_count": 0 if is_complete else 1, "skipped_count": 0 if is_complete else 1},
            outputs={"guild_id": "3097", "files": ["good.json"], "expected_members": manifest,
                     "is_upload_ready": True, "failed_members": [] if is_complete else failed})

    def upload(account=None, files=None, expected_members=None, **kwargs):
        calls.append(("upload", account))
        assert files == ["good.json"]
        assert expected_members is manifest
        return JobResult(ok=True, message="uploaded", stats={"ok_count": 1, "total_count": 1})

    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", download)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", upload)
    result = nikke_pipeline.run_nikke_pipeline(scope="all")
    assert calls == [("download", "partial"), ("upload", "partial"), ("download", "complete"), ("upload", "complete")]
    assert result.ok
    assert result.stats["ok_count"] == 2
    assert result.stats["failed_count"] == 0
    assert result.stats["upload_ok_count"] == 2
    assert result.stats["upload_total_count"] == 4
    assert result.stats["download_warning_count"] == 1
    assert result.stats["download_failed_member_count"] == 1
    assert result.outputs["unions"][0]["total_count"] == 3
    assert result.outputs["unions"][0]["download_failed_count"] == 1
    assert result.outputs["failures"] == []
    assert result.outputs["download_warnings"][0]["failed_members"] == failed
    assert "missing" in result.message
    assert "正常略過 1" in result.message


def test_all_member_download_failures_are_warnings_without_upload(monkeypatch):
    failed = [
        {"nickname": "missing-a", "member_id": "id-a", "message": "download failed"},
        {"nickname": "missing-b", "member_id": "id-b", "message": "download failed"},
    ]
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *args: ["account"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: object())
    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", lambda **kwargs: JobResult(
        ok=False,
        message="批次下載不完整",
        stats={"ok_count": 0, "total_count": 2, "failed_count": 2, "skipped_count": 0},
        outputs={"guild_id": "3097", "files": [], "expected_members": [],
                 "failed_members": failed, "is_upload_ready": False},
    ))
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not upload")))

    result = nikke_pipeline.run_nikke_pipeline()

    assert result.ok
    assert result.stats["failed_count"] == 0
    assert result.stats["download_warning_count"] == 1
    assert result.stats["download_failed_member_count"] == 2
    assert result.outputs["failures"] == []
    assert result.outputs["download_warnings"][0]["failed_members"] == failed
    assert "下載警告" in result.message

def test_moon_shadow_uses_same_cohort_and_keeps_legacy_success_on_outbox_failure(monkeypatch, tmp_path):
    import json
    from lib.jobs.moon_shadow_capture import MoonShadowTarget, capture_member
    snapshot = object()
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *_: ["moon", "star"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", lambda: snapshot)
    monkeypatch.setattr(nikke_pipeline, "resolve_character_sheet_target", lambda guild: ("sheet-" + guild, guild))
    stats = {"ok_count": 32, "total_count": 32, "failed_count": 0, "skipped_count": 0}
    rows = []
    player_ids = [str(100 + i) for i in range(32)]
    for player in player_ids:
        doc = tmp_path / (player + ".json")
        doc.write_text(json.dumps({"member_id": player, "expected_name_codes": ["123"], "nickname": "not included",
            "healthcheck_context": {"target_spreadsheet_id": "sheet-1"},
            "character_details": [{"name_code": 123, "sample": True, "unset": None}]}), encoding="utf8")
        rows.append(capture_member(doc, player, ["123"], "841", 1234567891234))
    calls = []

    def download(account, healthcheck_snapshot, moon_shadow_union):
        calls.append(("download", account))
        assert healthcheck_snapshot is snapshot
        assert moon_shadow_union == "1"
        return JobResult(ok=True, stats=stats, outputs={
            "guild_id": "1" if account == "moon" else "2",
            "files": [f"{p}.json" for p in player_ids],
            "expected_members": [{"member_id": p} for p in player_ids],
            **({"_moon_shadow_rows": rows} if account == "moon" else {}),
        })

    def upload(**kw):
        calls.append(("legacy", kw["account"]))
        return JobResult(ok=True, stats=stats, outputs={"sheet_id": kw["sheet_id"]})

    def broken_outbox(payload):
        calls.append(("outbox", payload["batchId"]))
        assert payload["scope"] == "moon" and len(payload["members"]) == 32
        assert payload["members"][0]["synchroLevel"] == 841
        assert payload["members"][0]["document"]["character_details"][0]["sample"] is True
        assert "nickname" not in payload["members"][0]["document"]
        raise OSError("mock sink unavailable")

    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", download)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", upload)
    logs = []
    monkeypatch.setattr(nikke_pipeline, "log_msg", logs.append)
    cfg = MoonShadowTarget("1", "sheet-1", "same-batch", broken_outbox)
    result = nikke_pipeline._run_nikke_pipeline("all", None, None, moon_shadow_target=cfg)
    assert result.ok
    assert calls == [("download", "moon"), ("legacy", "moon"), ("outbox", "same-batch"),
        ("download", "star"), ("legacy", "star")]
    assert logs == ["moon_shadow_outbox status=retry"]
