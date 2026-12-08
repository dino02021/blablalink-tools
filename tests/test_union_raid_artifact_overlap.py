"""Exercise the real raid download entry point with isolated fixture accounts."""
from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event, Lock

import pytest

from lib import api
from lib.jobs import union_raid_download as download, union_raid_pipeline as pipeline
from lib.jobs.common import JobResult, run_coro_sync


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def json(self):
        return self.payload

    async def text(self):
        pytest.fail("Raw upstream error body must not be read or logged")


@pytest.fixture
def game(monkeypatch, tmp_path):
    active = {"workers": 0, "peak": 0, "finished": [], "bad": set(), "remap": {}}
    lock = Lock()
    second_finished = Event()

    class Request:
        def __init__(self, slug):
            self.slug = slug

        async def post(self, endpoint, data):
            if endpoint == api.UNIONINFO_URL:
                union = active["remap"].get(self.slug, {"one": "11", "two": "22"}.get(self.slug, "11"))
                return FakeResponse({"data": {"card": {
                    "guild_id": union, "intl_open_id": "fixture.private", "nikke_area_id": "area",
                }}})
            assert endpoint in {api.UNION_RAID_URL, api.UNION_RAID_SEASON_URL}
            if endpoint == api.UNION_RAID_SEASON_URL:
                assert data["season_id"] == "1000012"
            with lock:
                active["workers"] += 1
                active["peak"] = max(active["peak"], active["workers"])
            try:
                if active.get("ordered") and self.slug == "one":
                    assert await asyncio.to_thread(second_finished.wait, 2)
                await asyncio.sleep(.14 if self.slug == "one" else .07)
                if self.slug in active["bad"]:
                    return FakeResponse(None, 503)
                return FakeResponse({"data": {"participate_data": [{
                    "nickname": f"fixture-{self.slug}", "squad": [],
                    "step": 1, "total_damage": 100, "day": 1,
                }]}})
            finally:
                with lock:
                    active["workers"] -= 1
                    active["finished"].append(self.slug)
                if self.slug == "two":
                    second_finished.set()

    class Context:
        def __init__(self, slug):
            self.request = Request(slug)

    def run(state, fn, *, fallback):
        return run_coro_sync(lambda: fn(Context(state["slug"])))

    monkeypatch.setattr(api, "UNION_RAID_TEMP_FILE", tmp_path / "raid.json")
    monkeypatch.setattr(download, "run_raid_request", run)
    monkeypatch.setattr(download, "load_session", lambda slug: {"slug": slug})
    monkeypatch.setattr(pipeline, "_resolve_accounts", lambda scope, account: ["one", "two"])
    monkeypatch.setattr(pipeline, "_resolve_account_union_meta",
                        lambda slug: {"union_id": {"one": "11", "two": "22"}[slug]})
    return active


def test_download_paths_are_unique_even_when_same_union_finishes_together(game, monkeypatch, tmp_path):
    class FixedClock:
        @staticmethod
        def now():
            return datetime(2026, 12, 8, 12, 0, 0)
    monkeypatch.setattr(api, "datetime", FixedClock)
    stale = tmp_path / "raid_11_stale.json"
    stale.write_text("never reuse an unrelated artifact")
    os.utime(stale, (2_000_000_000, 2_000_000_000))
    game["remap"]["two"] = "11"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda slug: download.run_union_raid_download(slug), ["one", "two"]))
    paths = [Path(job.outputs["data_path"]) for job in (first, second)]
    assert first.ok and second.ok
    assert paths[0] != paths[1] and stale not in paths
    assert all(path.is_file() for path in paths)
    assert [json.loads(path.read_text())["participate_data"][0]["username"] for path in paths] == [
        "fixture-one", "fixture-two",
    ]
    assert not list(tmp_path.glob("*.part"))


def test_explicit_season_writes_the_artifact_produced_by_that_request(game):
    job = download.run_union_raid_download("one", "12")
    assert job.ok and job.outputs["season_id"] == "12"
    assert json.loads(Path(job.outputs["data_path"]).read_text())["union_id"] == "11"


def test_failed_api_does_not_consume_stale_files(game, tmp_path):
    (tmp_path / "raid_11_old.json").write_text("{}")
    game["bad"].add("one")
    job = download.run_union_raid_download("one")
    assert not job.ok
    assert "API HTTP 503" in job.message
    assert "data_path" not in job.outputs


@pytest.mark.parametrize("parallel,expected_peak", [(False, 1), (True, 2)])
def test_full_pipeline_keeps_upload_and_plan_serial_under_out_of_order_reads(game, monkeypatch, parallel, expected_peak):
    monkeypatch.setenv("BLABLALINK_RAID_PARALLEL_DOWNLOADS", "1" if parallel else "0")
    game["ordered"] = parallel
    effects = []

    def upload(account, month, data_path):
        item = json.loads(Path(data_path).read_text())
        assert item["participate_data"][0]["username"] == f"fixture-{account}"
        assert month == "2026/12"
        effects.append((account, "upload"))
        return JobResult(ok=True, stats={"web_ok": True}, outputs={
            "sheet_id": f"test-{account}", "union_id": item["union_id"],
        })

    monkeypatch.setattr(pipeline, "run_union_raid_upload", upload)
    monkeypatch.setattr(pipeline, "_resolve_raid_plan_sheet_id", lambda result: result.outputs["sheet_id"])
    monkeypatch.setattr(pipeline, "run_raid_plan_web_app", lambda sheet:
                        effects.append((sheet[5:], "plan")) or JobResult(ok=True))
    result = pipeline.run_union_raid_pipeline(mode="full", scope="all", month="2026/12")
    assert result.ok
    assert game["peak"] == expected_peak
    assert game["finished"] == (["two", "one"] if parallel else ["one", "two"])
    assert effects == [("one", "upload"), ("one", "plan"), ("two", "upload"), ("two", "plan")]


@pytest.mark.parametrize("failure", ["wrong_union", "network"])
def test_failed_account_cannot_upload_the_siblings_file(game, monkeypatch, tmp_path, failure):
    monkeypatch.setenv("BLABLALINK_RAID_PARALLEL_DOWNLOADS", "1")
    if failure == "wrong_union":
        game["remap"]["one"] = "22"
    else:
        game["bad"].add("one")
    writes = []
    monkeypatch.setattr(pipeline, "run_union_raid_upload", lambda **kw:
                        writes.append(kw) or JobResult(ok=False))
    result = pipeline.run_union_raid_pipeline(mode="full", scope="all", month="2026/12")
    assert not result.ok
    assert len(writes) == 1 and writes[0]["account"] == "two"
    assert json.loads(Path(writes[0]["data_path"]).read_text())["participate_data"][0]["username"] == "fixture-two"
    assert result.outputs["failures"][0]["stage"] == "download"
    assert len(list(tmp_path.glob("raid_*.json"))) == 1


def test_missing_artifact_never_reaches_latest_file_fallback(game, monkeypatch):
    monkeypatch.setattr(pipeline, "run_union_raid_download", lambda **_: JobResult(ok=True))
    monkeypatch.setattr(pipeline, "run_union_raid_upload", lambda **_: pytest.fail("no artifact belongs to this account"))
    result = pipeline.run_union_raid_pipeline(mode="full", scope="all", month="2026/12")
    assert not result.ok
    assert [item["stage"] for item in result.outputs["failures"]] == ["download", "download"]



def test_explicit_historical_scope_keeps_sequential_reads(game, monkeypatch):
    monkeypatch.setenv("BLABLALINK_RAID_PARALLEL_DOWNLOADS", "1")
    result = pipeline.run_union_raid_pipeline(mode="download", scope="all", season_id="12")
    assert result.ok
    assert game["peak"] == 1
    assert game["finished"] == ["one", "two"]


@pytest.mark.parametrize("status", ["ok", "stale", "failed", "wrong_download"])
def test_second_roster_overlaps_first_upload_without_moving_any_writes(game, monkeypatch, status):
    monkeypatch.setenv("BLABLALINK_RAID_PARALLEL_DOWNLOADS", "1")
    monkeypatch.setenv("BLABLALINK_RAID_PREFETCH_ROSTER", "1")
    kicked = Event()
    events = []
    if status == "wrong_download":
        game["remap"]["two"] = "11"
    elif status == "stale":
        def fake_prefetch(*_):
            kicked.set()
            return -100, ("22", [{"uid": "fixture"}])
        monkeypatch.setattr(pipeline, "_isolated_raid_roster", fake_prefetch)

    def read(account, union_id):
        assert account == "two" and union_id == "22"
        kicked.set()
        if status == "failed":
            raise RuntimeError("fixture read failed")
        return union_id, [{"uid": "fixture"}]

    def write(account, month, data_path, **kwargs):
        events.append(account)
        if account == "one":
            assert kwargs == {}
            if status != "wrong_download":
                assert kicked.wait(2), "second roster did not start while first upload was active"
        elif status == "ok":
            assert kwargs == {"prefetched_roster": ("22", [{"uid": "fixture"}])}
        else:
            assert kwargs == {}, "failed or stale speculative data must never reach upload"
        return JobResult(ok=True, stats={"web_ok": True}, outputs={"sheet_id": account})

    monkeypatch.setattr(pipeline, "prefetch_union_raid_roster", read)
    monkeypatch.setattr(pipeline, "run_union_raid_upload", write)
    monkeypatch.setattr(pipeline, "_resolve_raid_plan_sheet_id", lambda result: result.outputs["sheet_id"])
    monkeypatch.setattr(pipeline, "run_raid_plan_web_app", lambda sheet: JobResult(ok=True))
    result = pipeline.run_union_raid_pipeline(mode="full", scope="all", month="2026/12")
    assert events == (["one"] if status == "wrong_download" else ["one", "two"])
    assert result.ok == (status != "wrong_download")
    if status == "wrong_download":
        assert not kicked.is_set()


def test_only_well_formed_matching_roster_reused():
    from lib.jobs.union_raid_upload import _matching_raid_roster

    expected = [{"uid": "example"}]
    assert _matching_raid_roster(("22", expected), "22") is expected
    for malformed in [None, ("11", expected), ("22", []), ("22", ["example"])]:
        assert _matching_raid_roster(malformed, "22") == []
