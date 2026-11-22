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
