# -*- coding: utf-8 -*-

import pytest

from lib.healthcheck_config import HealthcheckSnapshot
from lib.jobs import nikke_batch_download


def test_filter_checklist_items_matches_name_code_list():
    checklist = [(1007, "Alice"), (1008, "Bob"), (1009, "Carol")]

    assert nikke_batch_download._filter_checklist_items(
        checklist,
        ["1007", 1009, "bad"],
    ) == [(1007, "Alice"), (1009, "Carol")]


def test_build_user_character_lookup_adds_grade_and_core():
    assert nikke_batch_download._build_user_character_lookup(
        [
            {"name_code": 1007, "grade": 3, "core": 3},
            {"name_code": "1008", "grade": "2", "core": 0},
            {"name_code": 1009, "grade": None, "core": "bad"},
            {"grade": 1, "core": 1},
        ]
    ) == {
        "1007": {"grade": 3, "core": 3, "breakthrough": 6},
        "1008": {"grade": "2", "core": 0, "breakthrough": 2},
        "1009": {"grade": None, "core": "bad", "breakthrough": 0},
    }


@pytest.mark.asyncio
async def test_target_member_id_skips_unrelated_union(monkeypatch):
    async def union_info(_ctx):
        return "3097", "open-id", "area"

    async def guild_members(_ctx, **_kwargs):
        return "3097", [{"nickname": "Other", "member_id": "other-id"}]

    monkeypatch.setattr(nikke_batch_download, "fetch_union_info", union_info)
    monkeypatch.setattr(nikke_batch_download, "fetch_guild_members", guild_members)
    monkeypatch.setattr(nikke_batch_download, "resolve_character_sheet_target", lambda _guild: ("sheet", "Union"))
    monkeypatch.setattr(nikke_batch_download, "get_gspread_client", lambda: type("Client", (), {
        "open_by_key": lambda _self, _key: object(),
    })())
    monkeypatch.setattr(nikke_batch_download, "ensure_healthcheck_snapshot_current", lambda _snapshot: None)
    monkeypatch.setattr(nikke_batch_download, "validate_training_headers", lambda *_args, **_kwargs: "header")

    snapshot = HealthcheckSnapshot("common", "fingerprint", [], [], {})
    result = await nikke_batch_download._batch_download_with_ctx(
        object(),
        [],
        {},
        snapshot,
        target_member_id="target-id",
    )

    assert result["skip_reason"] == "指定成員不在此聯盟"
    assert result["total_count"] == 0


@pytest.mark.parametrize(
    "mode,expected_files,expected_captures",
    [("shadow", 32, 32), ("normal", 32, None), ("other_union", 32, None),
     ("single_member", 1, None), ("missing_sync", 32, 31), ("invalid_detail", 31, 31)],
)
def test_real_download_entry_and_detail_writer_for_shadow(monkeypatch, tmp_path, mode, expected_files, expected_captures):
    import json
    from types import SimpleNamespace
    from lib import api

    guild = "502" if mode == "other_union" else "501"
    roster = [{"nickname": f"fixture-{i}", "member_id": str(70000+i),
               "synchro_level": None if mode == "missing_sync" and i == 31 else str(401+i)}
              for i in range(32)]
    routes = []

    class FakeRequest:
        async def post(self, url, *, data):
            routes.append(url)
            if url == api.UNIONINFO_URL:
                body = {"card": {"guild_id": guild, "intl_open_id": "fixture", "nikke_area_id": "area"}}
            elif url == api.GUILDMEMBERS_URL:
                assert data["guild_id"] == guild
                body = {"items": roster}
            elif url == api.USER_CHARACTERS_URL:
                body = {"characters": [{"name_code": 1007, "grade": 3, "core": 2}]}
            elif url == api.CHAR_DETAILS_URL:
                assert data["name_codes"] == [1007]
                details = [{"name_code": 1007, "skill1_lv": 10}]
                if mode == "invalid_detail" and data["intl_open_id"] == "70031":
                    details = []
                body = {"state_effects": [], "character_details": details}
            else:
                pytest.fail(f"Unexpected URL: {url}")

            async def response_json():
                return {"data": body}

            return SimpleNamespace(status=200, json=response_json)

    async def session_runner(_state, handler):
        return await handler(SimpleNamespace(request=FakeRequest()))

    monkeypatch.setattr(nikke_batch_download, "load_session", lambda _: {"fixture": True})
    monkeypatch.setattr(nikke_batch_download, "resolve_character_sheet_target", lambda _: ("fixture-sheet", "Fixture"))
    monkeypatch.setattr(nikke_batch_download, "get_gspread_client", lambda: object())
    monkeypatch.setattr(nikke_batch_download, "open_training_workbook", lambda _client, _key: object())
    monkeypatch.setattr(nikke_batch_download, "initial_training_worksheets", lambda *_a, **_k: None)
    monkeypatch.setattr(nikke_batch_download, "ensure_healthcheck_snapshot_current", lambda _: None)
    monkeypatch.setattr(nikke_batch_download, "validate_training_headers", lambda *_a, **_k: "fixture-header")
    snapshot = HealthcheckSnapshot("fixture-config", "fixture-fingerprint", [], [(1007, "Fixture")], {})
    result = nikke_batch_download.run_nikke_batch_download(
        account="fixture", healthcheck_snapshot=snapshot, output_dir=tmp_path, session_runner=session_runner,
        moon_shadow_union=None if mode == "normal" else "501",
        target_member_id="70000" if mode == "single_member" else None,
    )

    assert result.ok is (mode != "invalid_detail")
    assert result.stats["ok_count"] == len(result.outputs["files"]) == expected_files
    assert result.stats["total_count"] == (1 if mode == "single_member" else 32)
    assert routes.count(api.UNIONINFO_URL) == routes.count(api.GUILDMEMBERS_URL) == 1
    assert routes.count(api.CHAR_DETAILS_URL) == result.stats["total_count"]
    assert routes.count(api.USER_CHARACTERS_URL) == result.stats["total_count"]
    expected_ids = {x["member_id"] for x in result.outputs["expected_members"]}
    assert {json.loads((tmp_path / name).read_text(encoding="utf-8"))["member_id"]
            for name in result.outputs["files"]} == expected_ids
    if expected_captures is None:
        assert "_moon_shadow_rows" not in result.outputs
    else:
        captured = result.outputs["_moon_shadow_rows"]
        assert len(captured) == expected_files
        good = [x for x in captured if x is not None]
        assert len(good) == expected_captures
        assert {r["player"] for r in good} == expected_ids - ({"70031"} if mode == "missing_sync" else set())
        assert good[0]["synchroLevel"] == 401
        assert good[0]["document"]["character_details"][0]["skill1_lv"] == 10
        assert good[0]["document"]["character_details"][0]["breakthrough"] == 5
        assert good[0]["document"]["healthcheck_context"]["target_spreadsheet_id"] == "fixture-sheet"
        assert "nickname" not in good[0]["document"]
