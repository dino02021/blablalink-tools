"""Read-only sync roster transport verification; never calls upload or fallback."""
import hmac
import importlib.metadata
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def probe():
    import lib.api
    import lib.utils
    from lib.jobs.sync_upload import _load_union_account_map_from_env, _normalize_sync_members
    from lib.jobs.session_runtime import reuse_browser_for_operation, run_request_in_operation

    lib.api.log_exc = lib.utils.log_exc = lambda *_: None
    assert importlib.metadata.version("playwright") == sys.argv[2]
    key = bytes.fromhex(sys.stdin.readline().strip())
    by_account = _load_union_account_map_from_env()
    assert len(by_account) == len({item["username"] for item in by_account}) == 2
    documents, timings = [], []
    t = time.perf_counter()
    with reuse_browser_for_operation():
        for item in by_account:
            state = lib.utils.load_session(item["username"])
            assert state
            started = time.perf_counter()
            union, raw = run_request_in_operation(state, lib.api.fetch_guild_members)
            timings.append(time.perf_counter() - started)
            assert str(union).strip() == item["union_id"] and len(raw) == 32
            normalized = _normalize_sync_members(raw)
            ids = {r["member_id"] for r in normalized}
            assert len(normalized) == len(ids) == 32 and "" not in ids
            documents.append([item["username"], union, raw, normalized])
    wire = json.dumps(documents, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    print(json.dumps(dict(version=importlib.metadata.version("playwright"), seconds=round(time.perf_counter()-t,3),
                          per_account=[round(x,3) for x in timings], count=64, proof=hmac.digest(key,wire,"sha256").hex())))


def compare():
    key = os.urandom(32).hex()
    results = []
    for path, version in zip(sys.argv[1:], ("1.41.2", "1.65.3"), strict=True):
        injected = {**os.environ, "PYTHONPATH":os.pathsep.join((str(Path(path).resolve()),str(Path.cwd()))), "PYTHONNOUSERSITE":"1"}
        run = subprocess.run([sys.executable,"-m","sync_roster_compare_local","--worker",version], input=key+"\n",
                             text=True,capture_output=True,env=injected,timeout=25)
        if run.returncode: raise SystemExit(f"read-only comparison aborted at cohort {len(results)+1}; no data accepted")
        results.append(json.loads(run.stdout.strip().splitlines()[-1]))
    equal = len(results)==2 and hmac.compare_digest(results[0]["proof"],results[1]["proof"])
    for row in results: del row["proof"]
    print(json.dumps(dict(equal=equal, results=results)))
    if not equal: raise SystemExit(1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]: probe()
    else: compare()
