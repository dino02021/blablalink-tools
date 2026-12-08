"""Synthetic guard/ordering coverage; never contacts a live service."""
import asyncio
import json
from threading import Lock
from types import SimpleNamespace

import pytest

from lib.healthcheck_config import HealthcheckSnapshot, build_download_context
from lib.jobs import nikke_parallel_read as parallel, nikke_pipeline
from lib.jobs.common import JobResult


def _snapshot():
    return HealthcheckSnapshot(
        "role-sheet", "control", [{"name_code": 7, "name": "Example"}],
        [(7, "Example")], {"7": [None, None, None]},
    )


def _read_fixture(tmp_path, account, guild, member, omitted=()):
    filename = "member_character_details.json"
    target_sheet_id = guild + "-sheet"
    document = {
        "nickname": f"Fixture {member}",
        "member_id": member,
        "expected_name_codes": ["7"],
        "healthcheck_context": build_download_context(_snapshot(), target_sheet_id, "2" * 64),
        "character_details": [{"name": "Example", "name_code": 7, "functions": [{}, {}, {}]}],
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / filename).write_text(json.dumps(document), encoding="utf-8")
    result = JobResult(
        ok=not omitted,
        outputs={
            "guild_id": guild, "is_upload_ready": True,
            "files": [filename],
            "expected_members": [{
                "nickname": document["nickname"],
                "member_id": member,
                "expected_name_codes": ["7"],
            }],
            "failed_members": [{"member_id": identity} for identity in omitted],
            "skipped_members": [],
        },
        stats={"account": account, "ok_count": 1, "failed_count": len(omitted),
               "total_count": 1 + len(omitted), "skipped_count": 0},
    )
    reasons = {identity: (200, "1301002", "GetUserCharacters") for identity in omitted}
    return result, reasons


@pytest.fixture
def pair(monkeypatch, tmp_path):
    monkeypatch.setattr(parallel, "resolve_character_sheet_target", lambda guild: (guild + "-sheet", "Fixture"))
    folders = [tmp_path / "first", tmp_path / "second"]
    readings = [
        _read_fixture(folders[0], "A", "guild-A", "m-A"),
        _read_fixture(folders[1], "B", "guild-B", "m-B", ["m-c", "m-d"]),
    ]
    profile = {}
    for account, (result, reasons), folder in zip(("A", "B"), readings, folders):
        summary = parallel.check_download(account, _snapshot(), result, reasons, folder)
        profile[summary.guild] = summary.profile()
    return readings, folders, profile


def test_guard_accepts_only_exact_profile(pair, monkeypatch, tmp_path):
    readings, folders, profile = pair
    monkeypatch.setattr(parallel, "_gather", lambda *_args: (readings, folders, 3.0, False))
    parsed = parallel.parse_profile(json.dumps(profile))
    assert parsed == profile
    accepted = parallel.prepare_parallel_reads(["A", "B"], _snapshot(), tmp_path, parsed)
    assert accepted == {"A": (readings[0][0], folders[0]), "B": (readings[1][0], folders[1])}
    # Same failure count and service code, wrong member: discard both.
    readings[1][0].outputs["failed_members"][0]["member_id"] = "replacement"
    readings[1][1]["replacement"] = (200, "1301002", "GetUserCharacters")
    assert parallel.prepare_parallel_reads(["A", "B"], _snapshot(), tmp_path, parsed) is None


@pytest.mark.parametrize("bad", ["", "null", "[]", '{"x": 1}', '{"x": {}, "y": {}}'])
def test_missing_or_malformed_secret_cannot_activate(bad):
    assert parallel.parse_profile(bad) is None


@pytest.mark.parametrize("change", ["unsafe_name", "invalid_content", "unexpected_code", "invalid_identity"])
def test_invalid_read_falls_back_instead_of_using_partial_artifacts(pair, monkeypatch, tmp_path, change):
    readings, folders, profile = pair
    monkeypatch.setattr(parallel, "_gather", lambda *_args: (readings, folders, 0.0, False))
    if change == "unsafe_name":
        readings[1][0].outputs["files"][0] = "../member.json"
    elif change == "unexpected_code":
        readings[1][1]["m-c"] = (200, "1300018", "GetUserCharacters")
    elif change == "invalid_identity":
        readings[1][0].stats["account"] = "A"
    else:
        folder_file = folders[1] / readings[1][0].outputs["files"][0]
        document = json.loads(folder_file.read_text(encoding="utf-8"))
        document["character_details"][0]["functions"] = []
        folder_file.write_text(json.dumps(document), encoding="utf-8")
    assert parallel.prepare_parallel_reads(["A", "B"], _snapshot(), tmp_path, profile) is None


def test_gate_stops_launches_on_429_and_observes_retry_after():
    proxy = lambda value: SimpleNamespace(value=value)
    gate = parallel.Gate(Lock(), proxy(0.0), proxy(0), proxy(False), .05)
    gate.observe(429, "", "1")
    assert gate.throttled.value and gate.next_start.value > 0
    with pytest.raises(parallel.ReadCooldown):
        asyncio.run(gate.acquire())


@pytest.mark.parametrize("prefetch_outcome", ["good", "fallback", "throttled"])
def test_pipeline_never_uploads_speculative_data_on_failed_guard(prefetch_outcome, pair, monkeypatch):
    from lib.jobs.session_runtime import _active_browser
    readings, folders, profile = pair
    events = []
    monkeypatch.setenv(parallel.PROFILE_ENV, json.dumps(profile))
    monkeypatch.setattr(nikke_pipeline, "_resolve_accounts", lambda *_arg: ["A", "B"])
    monkeypatch.setattr(nikke_pipeline, "load_healthcheck_snapshot", _snapshot)
    monkeypatch.setattr(nikke_pipeline, "resolve_character_sheet_target", lambda guild: (guild + "-sheet", "Fixture"))

    def prepare(*_args):
        assert _active_browser.get() is None
        events.append("prepare isolated reads")
        if prefetch_outcome == "throttled":
            raise parallel.ReadCooldown("provider throttled")
        if prefetch_outcome == "fallback":
            return None
        return {"A": (readings[0][0], folders[0]), "B": (readings[1][0], folders[1])}

    def serial(account, **_kwargs):
        events.append(f"serial {account}")
        return readings[0 if account == "A" else 1][0]

    def upload(account, **kwargs):
        assert (_active_browser.get() is not None) == (prefetch_outcome == "good")
        directory = kwargs.get("input_dir")
        if prefetch_outcome == "good":
            assert directory == folders[0 if account == "A" else 1]
        else:
            assert directory is None
        events.extend((f"write {account}", f"ack {account}"))
        return JobResult(ok=True, stats={"ok_count": 1, "total_count": 1})

    monkeypatch.setattr(nikke_pipeline, "prepare_parallel_reads", prepare)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_batch_download", serial)
    monkeypatch.setattr(nikke_pipeline, "run_nikke_upload", upload)

    result = nikke_pipeline.run_nikke_pipeline(scope="all")
    assert _active_browser.get() is None
    if prefetch_outcome == "good":
        assert result.ok and events == ["prepare isolated reads", "write A", "ack A", "write B", "ack B"]
    elif prefetch_outcome == "fallback":
        assert result.ok and events == ["prepare isolated reads", "serial A", "write A", "ack A",
                                        "serial B", "write B", "ack B"]
    else:
        assert not result.ok and events == ["prepare isolated reads"]

def test_private_profile_bootstrap_requires_the_exact_historical_pair():
    result = JobResult(ok=False, outputs={"failed_members": [{"nickname": "Fixture A"}, {"nickname": "Fixture B"}]})
    parallel._expected_historical_pair('["Fixture B", "Fixture A"]', [(result, {})])
    with pytest.raises(ValueError):
        parallel._expected_historical_pair('["Wrong Person", "Fixture A"]', [(result, {})])

@pytest.mark.parametrize("changed", [False, True])
def test_speculative_upload_rechecks_live_roster_before_accessing_sheet(monkeypatch, changed):
    from lib.jobs import nikke_upload

    async def fetch_info(_context):
        return ("guild-a", "unused", "area")

    async def fetch_members(_context, *, guild_id, nikke_area_id):
        assert guild_id == "guild-a" and nikke_area_id == "area"
        return "guild-a", [{"member_id": "changed" if changed else "original"}]

    async def run_with_session(_state, handler):
        return await handler(object())

    monkeypatch.setattr(nikke_upload, "load_session", lambda _account: {"cookies": []})
    monkeypatch.setattr(nikke_upload, "fetch_union_info", fetch_info)
    monkeypatch.setattr(nikke_upload, "fetch_guild_members", fetch_members)
    monkeypatch.setattr(nikke_upload, "run_with_session_context", run_with_session)
    monkeypatch.setattr(nikke_upload, "resolve_character_sheet_target", lambda *_args, **_kwargs: ("sheet", "Fixture"))
    roster = ("guild-a", parallel._id_hash({"original"}))
    if not changed:
        assert nikke_upload.resolve_character_sheet_for_account("A", expected_roster=roster) == ("guild-a", "sheet", "Fixture")
    else:
        result = nikke_upload.run_nikke_upload("A", expected_roster=roster)
        assert not result.ok and "名單已變更" in result.message
