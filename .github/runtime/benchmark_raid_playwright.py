"""Read-only comparison of Chromium-backed game API responses.

This script cannot upload a worksheet, notify a Web App or update a plan.
Only sanitized timings and matched aggregate counts are published.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
from time import perf_counter

from lib.api import _build_union_raid_output, fetch_guild_members, fetch_union_info
from lib.constants import UNION_RAID_URL
from lib.jobs.session_runtime import (
    reuse_browser_for_operation,
    run_request_in_operation,
    run_with_operation_browser,
)
from lib.jobs.union_raid_pipeline import _load_union_account_map_from_env
from lib.utils import load_session

_EXPECTED_DECEMBER_ATTACKS = {"3097": 93, "5010": 96}


async def _raid(context):
    guild_id, open_id, area_id = await fetch_union_info(context)
    if not guild_id or not open_id or not area_id:
        return None
    response = await context.request.post(
        UNION_RAID_URL, data={"guild_id": guild_id, "intl_open_id": open_id, "nikke_area_id": area_id}
    )
    if response.status != 200:
        return None
    return _build_union_raid_output(await response.json(), str(guild_id))


def _hash(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _timed(callback):
    started = perf_counter()
    result = callback()
    return result, round(perf_counter() - started, 3)


def collect(transport: str):
    def unexpected_fallback():
        raise RuntimeError("Benchmark requires an isolated run-scoped browser")

    def browser(state, fn: Callable):
        return run_with_operation_browser(state, fn, fallback=unexpected_fallback)

    invoke = browser if transport == "browser" else run_request_in_operation
    accounts = {}
    for item in _load_union_account_map_from_env():
        guild_id, username = item.get("union_id"), item.get("username")
        if guild_id in _EXPECTED_DECEMBER_ATTACKS:
            if guild_id in accounts or not username:
                raise RuntimeError("The benchmark requires exactly two unique mapped accounts")
            accounts[guild_id] = username

    if list(sorted(accounts)) != list(sorted(_EXPECTED_DECEMBER_ATTACKS)):
        raise RuntimeError("Missing required mapped account; no requests made")

    results = []
    started = perf_counter()
    with reuse_browser_for_operation():
        for guild_id, username in accounts.items():
            state = load_session(username)
            if not state:
                raise RuntimeError("Missing required saved account session")
            raid, raid_sec = _timed(lambda: invoke(state, _raid))
            roster, roster_sec = _timed(lambda: invoke(state, fetch_guild_members))
            if not raid or raid.get("union_id") != guild_id or str(roster[0]) != guild_id:
                raise RuntimeError("Game did not return the same expected union")
            pairs = {
                (m["username"], int(a["damage"]))
                for m in raid.get("participate_data", []) for a in m["data"] if a["damage"]
            }
            if len(pairs) != _EXPECTED_DECEMBER_ATTACKS[guild_id] or len(roster[1]) != 32:
                raise RuntimeError("Game records no longer match the known December scope; stopped")
            results.append({
                "union": guild_id, "attacks": len(pairs), "roster": len(roster[1]), "raid_sec": raid_sec,
                "roster_sec": roster_sec, "raid_hash": _hash(raid), "roster_hash": _hash(roster[1]),
            })
    return {"version": version("playwright"), "transport": transport,
            "wall_sec": round(perf_counter() - started, 3), "data": results}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--transport", choices=["browser", "request"], default="browser")
    parser.add_argument("--compare", nargs=2, type=Path)
    args = parser.parse_args()
    if args.compare:
        first, second = [json.loads(path.read_text()) for path in args.compare]
        a, b = [{row["union"]: (row["raid_hash"], row["roster_hash"]) for row in sample["data"]}
                for sample in (first, second)]
        if a != b:
            raise RuntimeError("Raid or roster response differs between Playwright environments")
        print("Matching game read fingerprints for both December account scopes.")
        return
    if not args.output:
        parser.error("expected --output")
    result = collect(args.transport)
    args.output.write_text(json.dumps(result))
    for row in result["data"]:
        row.pop("raid_hash")
        row.pop("roster_hash")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
