from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
from importlib.metadata import version
from statistics import median
from time import perf_counter

from playwright.async_api import async_playwright
from lib.api import _build_union_raid_output, fetch_guild_members, fetch_union_info
from lib.constants import UNION_RAID_URL
from lib.jobs.union_raid_pipeline import _load_union_account_map_from_env
from lib.utils import load_session

EXPECTED = {"3097": 93, "5010": 96}

def load_pair():
    pair = {}
    for account in _load_union_account_map_from_env():
        gid = account["union_id"]
        if gid not in EXPECTED:
            continue
        if gid in pair:
            raise RuntimeError("Ambiguous account")
        state = load_session(account["username"])
        if not state:
            raise RuntimeError("Missing session")
        pair[gid] = state
    if set(pair) != set(EXPECTED):
        raise RuntimeError("Missing expected accounts")
    return pair

async def read(browser, gid, state):
    started = perf_counter()
    ctx = await browser.new_context(storage_state=deepcopy(state))
    try:
        identity, open_id, area = await fetch_union_info(ctx)
        if str(identity) != gid or not open_id or not area:
            raise RuntimeError("Unexpected league identity")
        response = await ctx.request.post(UNION_RAID_URL, data={
            "guild_id": identity, "intl_open_id": open_id, "nikke_area_id": area}, timeout=15000)
        if response.status != 200:
            raise RuntimeError("Game response not successful")
        raid = _build_union_raid_output(await response.json(), gid)
        if not raid or raid.get("union_id") != gid:
            raise RuntimeError("Unrecognized raid content")
        rows = Counter((m["username"], int(a["damage"])) for m in raid["participate_data"]
                       for a in m["data"] if a["damage"])
        if sum(rows.values()) != EXPECTED[gid]:
            raise RuntimeError("Unexpected number of attacks")
        raid_done = perf_counter()
        identity, roster = await fetch_guild_members(ctx, gid, area)
        if str(identity) != gid or len(roster) != 32:
            raise RuntimeError("Unrecognized roster")
        return (raid, roster), (started, raid_done, perf_counter())
    finally:
        await ctx.close()

async def run_trial(browser, pair, parallel, reverse):
    order = list(reversed(pair)) if reverse else list(pair)
    tick = perf_counter()
    if parallel:
        async with asyncio.TaskGroup() as tasks:
            pending = {gid: tasks.create_task(asyncio.wait_for(read(browser, gid, pair[gid]), 35))
                       for gid in order}
        out = {gid: task.result() for gid, task in pending.items()}
    else:
        out = {gid: await asyncio.wait_for(read(browser, gid, pair[gid]), 35) for gid in order}
    elapsed = perf_counter() - tick
    starts, raid_ends, ends = zip(*(times for _, times in out.values()))
    overlap = min(raid_ends) - max(starts)
    if parallel and overlap <= 0:
        raise RuntimeError("No observed download overlap")
    return {gid: data for gid, (data, _) in out.items()}, elapsed, max(0, overlap), sum(e-s for s,e in zip(starts,ends))

async def main():
    pair = load_pair()
    stats = {False: [], True: []}
    accum = {False: [], True: []}
    all_data = None
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            print(f"browser=chromium playwright={version('playwright')} trials=3 each", flush=True)
            for index, mode in enumerate((False, True, True, False, False, True)):
                data, elapsed, overlapping, sum_req = await run_trial(browser, pair, mode, (index // 2) % 2 == 1)
                if all_data is None:
                    all_data = data
                if data != all_data:
                    raid_diff = any(data[g][0] != all_data[g][0] for g in pair)
                    roster_diff = any(data[g][1] != all_data[g][1] for g in pair)
                    print(f"parity=false raid_diff={raid_diff} roster_diff={roster_diff}", flush=True)
                    raise RuntimeError("Full comparison mismatch")
                stats[mode].append(elapsed)
                accum[mode].append(sum_req)
                print(f"{'parallel' if mode else 'serial'} wall={elapsed:.3f}s raid_overlap={overlapping:.3f}s parity=ok", flush=True)
                await asyncio.sleep(1)
            print(f"median serial={median(stats[False]):.3f}s parallel={median(stats[True]):.3f}s", flush=True)
            print("both alliances verified: Moon 93 attacks / 32 roster; Star 96 attacks / 32 roster", flush=True)
        finally:
            await browser.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        raise SystemExit("Read-only comparison failed; no writes performed") from None
