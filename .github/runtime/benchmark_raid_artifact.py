"""Readonly hosted A/B for the exact production download entry point."""
import contextlib
import io
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

from lib import api
from lib.jobs import union_raid_pipeline as pipeline

EXPECTED = {"3097": 93, "5010": 96}

def forbidden(*args, **kwargs):
    raise RuntimeError("Dry run cannot use Sheets or WebApp")

def collect(root, parallel):
    if parallel:
        os.environ["BLABLALINK_RAID_PARALLEL_DOWNLOADS"] = "1"
    else:
        os.environ.pop("BLABLALINK_RAID_PARALLEL_DOWNLOADS", None)
    root.mkdir()
    api.UNION_RAID_TEMP_FILE = root / "blablalink_union_raid.json"
    start = perf_counter()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        result = pipeline.run_union_raid_pipeline(mode="download", scope="all")
    elapsed = perf_counter() - start
    if not result.ok or result.stats["ok_count"] != 2:
        raise RuntimeError("Download did not return both mapped alliances")
    payloads = {}
    paths = set()
    for record in result.outputs["results"]:
        output = record["download"]["outputs"]
        gid = str(output["union_id"])
        path = Path(output["data_path"]).resolve()
        if gid in payloads or path.parent != root.resolve() or path in paths:
            raise RuntimeError("Aliased or unexpected download path")
        raw = path.read_bytes()
        data = json.loads(raw)
        cuts = sum(1 for user in data["participate_data"] for attack in user["data"] if attack["damage"])
        if data["union_id"] != gid or cuts != EXPECTED[gid] or str(record["union_id"]) != gid:
            raise RuntimeError("Wrong union, duplicate record, or missing damage")
        payloads[gid] = raw
        paths.add(path)
    if set(payloads) != set(EXPECTED) or {p.resolve() for p in root.iterdir()} != paths:
        raise RuntimeError("Artifacts did not match both mapped unions")
    return elapsed, payloads

def main():
    pipeline.run_union_raid_upload = forbidden
    pipeline.run_raid_plan_web_app = forbidden
    pipeline.resolve_latest_union_upload_month = forbidden
    values = {True: [], False: []}
    reference = None
    with TemporaryDirectory(prefix="raid-download-bench-") as d:
        for i, parallel in enumerate((False, True, True, False, False, True)):
            elapsed, actual = collect(Path(d) / str(i), parallel)
            if reference is None:
                reference = actual
            if reference != actual:
                raise RuntimeError("Byte parity failed")
            values[parallel].append(elapsed)
            print(f"{'parallel' if parallel else 'serial'} wall={elapsed:.3f}s exact=2/2", flush=True)
            sleep(1)
    print(f"median serial={median(values[False]):.3f}s parallel={median(values[True]):.3f}s", flush=True)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Read-only artifact check failed") from None
