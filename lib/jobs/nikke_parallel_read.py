"""Guarded two-account training reads. No writes or notifications in workers."""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
from multiprocessing import get_context
import os
from pathlib import Path
import re
from collections import defaultdict
from statistics import median
import tempfile
import time
import unicodedata
from unittest.mock import patch

from .. import log as project_log
from ..healthcheck_config import load_healthcheck_snapshot, validate_download_context
from ..log import log_msg
from ..utils import run_with_session_context
from .common import JobResult
from .nikke_batch_download import run_nikke_batch_download
from .nikke_transport_probe import diagnostic_request_context
from .nikke_upload import resolve_character_sheet_target


PACE = .05
EXPECTED_SERVICE_CODE = "1301002"
TEMPORARY_SERVICE_CODE = "1300018"
PROFILE_ENV = "BLABLALINK_NIKKE_PARALLEL_PROFILE"
EXPECTED_NAMES_ENV = "BLABLALINK_NIKKE_EXPECTED_MISSING_NAMES"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest()


def _id_hash(ids):
    return _hash(sorted(ids))


class ReadCooldown(RuntimeError):
    """Do not immediately rerun production requests after explicit throttling."""


@dataclass
class Gate:
    guard: object
    next_start: object
    temporary_errors: object
    throttled: object
    interval: float

    async def acquire(self):
        while True:
            with self.guard:
                if self.throttled.value or self.temporary_errors.value >= 3:
                    raise ReadCooldown("Speculative training read stopped")
                now = time.monotonic()
                delay = self.next_start.value - now
                if delay <= 0:
                    self.next_start.value = now + self.interval
                    return
            await asyncio.sleep(delay)

    def observe(self, status, code, retry_after):
        if status != 429 and status != 503 and code != TEMPORARY_SERVICE_CODE:
            return
        delay = 1.0
        if retry_after and status in (429, 503):
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                try:
                    delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
                except (TypeError, ValueError, OverflowError, AttributeError):
                    delay = 1.0
            if not math.isfinite(delay):
                delay = 1.0
        with self.guard:
            self.temporary_errors.value += 1
            if status == 429 or retry_after and status == 503:
                # Stop this job's speculative reads on explicit throttling.
                # A later scheduled run can retry; do not fall back immediately.
                self.throttled.value = True
            self.next_start.value = max(self.next_start.value, time.monotonic() + max(1.0, delay))


class _ObservedRequests:
    def __init__(self, original, gate, reasons, timings):
        self.original = original
        self.gate = gate
        self.reasons = reasons
        self.timings = timings

    async def post(self, url, **kwargs):
        started = time.perf_counter()
        await self.gate.acquire()
        granted = time.perf_counter()
        response = await self.original.post(url, **kwargs)
        received = time.perf_counter()
        endpoint = url.rsplit("/", 1)[-1]
        if self.timings is not None:
            safe = endpoint if endpoint in {"CheckLogin", "GetUserCharacters", "GetUserCharacterDetails", "GetUnionInfo"} else "other"
            self.timings[safe].append((granted - started, received - granted))
        code = ""
        body = kwargs.get("data")
        if url.rsplit("/", 1)[-1] in {"GetUserCharacters", "GetUserCharacterDetails"} and isinstance(body, dict):
            try:
                content = await response.json()
                code = str(content.get("code", content.get("ret", ""))) if isinstance(content, dict) else ""
            except Exception:
                pass
            member = str(body.get("intl_open_id", ""))
            self.reasons[member] = (response.status, code, url.rsplit("/", 1)[-1])
        self.gate.observe(response.status, code, response.headers.get("retry-after", ""))
        return response


def _download_worker(account, snapshot, output_dir, gate):
    reasons = {}
    timings = defaultdict(list) if os.getenv("NIKKE_LATENCY_TRACE") == "1" else None
    lifetime = time.perf_counter()
    lifecycle = {"setup": 0., "close": 0.}
    transport_protocols = {}

    async def runner(state, handler):
        runner_start = time.perf_counter()
        close_start = None
        async def wrap(ctx):
            nonlocal close_start
            lifecycle["setup"] += time.perf_counter() - runner_start
            async def execute(transport):
                class Context:
                    request = _ObservedRequests(transport, gate, reasons, timings)
                return await handler(Context())
            try:
                if os.getenv("NIKKE_DIAGNOSTIC_HTTPX") != "1":
                    return await execute(ctx.request)
                async with diagnostic_request_context(ctx, transport_protocols) as candidate:
                    return await execute(candidate)
            finally:
                close_start = time.perf_counter()
        try:
            return await run_with_session_context(state, wrap)
        finally:
            if close_start is not None:
                lifecycle["close"] += time.perf_counter() - close_start

    # Child processes are isolated. Keep speculative diagnostics out of public
    # Action logs; only the parent emits count/time/verdict records.
    with patch.object(project_log, "log", lambda _line: None):
        result = run_nikke_batch_download(
            account=account,
            healthcheck_snapshot=snapshot,
            output_dir=output_dir,
            session_runner=runner,
        )
    if timings is not None:
        clauses = []
        for key, times in sorted(timings.items()):
            waits, calls = zip(*times)
            ranked = sorted(calls)
            p90 = ranked[math.ceil(.90 * len(ranked)) - 1]
            clauses.append(f"{key}:n={len(times)},gate_s={sum(waits):.3f},response_s={sum(calls):.3f},median_s={median(calls):.3f},p90_s={p90:.3f}")
        print(f"nikke_trace worker_s={time.perf_counter()-lifetime:.3f} setup_s={lifecycle['setup']:.3f} close_s={lifecycle['close']:.3f} " + " ".join(clauses), flush=True)
    if transport_protocols:
        count = sum(transport_protocols.values())
        h2 = transport_protocols.get("HTTP/2", 0)
        print(f"nikke_transport negotiated_h2={h2} total_responses={count}", flush=True)
    return result, reasons


@dataclass(frozen=True)
class ReadSummary:
    guild: str
    member_hashes: dict[str, str]
    expected_failures: frozenset[str]

    def profile(self):
        return {
            "total": len(self.member_hashes) + len(self.expected_failures),
            "missing": len(self.expected_failures),
            "roster_sha256": _id_hash(set(self.member_hashes) | self.expected_failures),
            "missing_sha256": _id_hash(self.expected_failures),
        }


def check_download(account, snapshot, result, reasons, directory):
    """Validate all saved per-member documents without logging any identifying data."""
    outputs = result.outputs
    stats = result.stats
    guild = str(outputs.get("guild_id") or "")
    if not guild or stats.get("account") != account or not outputs.get("is_upload_ready"):
        raise ValueError("Speculative download was not usable")
    if outputs.get("skip_reason") or outputs.get("skipped_members") or stats.get("skipped_count"):
        raise ValueError("Unexpected skip from speculative download")
    planned = outputs["expected_members"]
    files = outputs["files"]
    failures = outputs["failed_members"]
    if (not isinstance(files, list) or not isinstance(planned, list) or not isinstance(failures, list)
            or not (len(files) == len(planned) == stats.get("ok_count"))
            or len(failures) != stats.get("failed_count")
            or len(files) + len(failures) != stats.get("total_count")
            or len(set(files)) != len(files)):
        raise ValueError("Speculative download counts were inconsistent")
    missing = set()
    for failed in failures:
        member = str(failed.get("member_id") or "")
        if (not member or member in missing
                or reasons.get(member) != (200, EXPECTED_SERVICE_CODE, "GetUserCharacters")):
            raise ValueError("Unexpected response in speculative download")
        missing.add(member)
    target_sheet_id, _ = resolve_character_sheet_target(guild)
    header = None
    hashes = {}
    for filename, expected in zip(files, planned):
        member = str(expected.get("member_id") or "")
        if not member or member in missing or member in hashes or Path(filename).name != filename:
            raise ValueError("Invalid member or artifact identity in speculative download")
        file = directory / filename
        if not file.is_file() or file.is_symlink():
            raise ValueError("Missing or unsafe speculative artifact")
        document = json.loads(file.read_text(encoding="utf-8"))
        context = document.get("healthcheck_context")
        received = context.get("target_header_fingerprint") if isinstance(context, dict) else None
        if not isinstance(received, str) or not _DIGEST.fullmatch(received) or header not in (None, received):
            raise ValueError("Inconsistent header fingerprint in speculative download")
        header = received
        validate_download_context(document, snapshot, target_sheet_id, header)
        if (str(document.get("member_id") or "") != member
                or str(document.get("nickname") or "") != str(expected.get("nickname") or "")
                or {str(code) for code in document.get("expected_name_codes", [])}
                != {str(code) for code in expected.get("expected_name_codes", [])}):
            raise ValueError("Speculative artifact does not match requested member and roles")
        hashes[member] = _hash(document)
    return ReadSummary(guild, hashes, frozenset(missing))


def parse_profile(raw):
    """Malformed/missing protected profile leaves legacy serial mode selected."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or len(data) != 2:
            return None
        for guild, roster in data.items():
            if not guild or not isinstance(roster, dict):
                return None
            if set(roster) != {"total", "missing", "roster_sha256", "missing_sha256"}:
                return None
            if type(roster["total"]) is not int or roster["total"] <= 0:
                return None
            if type(roster["missing"]) is not int or not 0 <= roster["missing"] < roster["total"]:
                return None
            if not all(isinstance(roster[k], str) and _DIGEST.fullmatch(roster[k])
                       for k in ("roster_sha256", "missing_sha256")):
                return None
        if sum(entry["missing"] for entry in data.values()) != 2:
            return None
        return data
    except (TypeError, ValueError):
        return None


def _gather(accounts, snapshot, parent, parallel, stage):
    """Returns ordered results; only exactly two isolated browser processes can run."""
    started = time.perf_counter()
    # A Linux fork would copy the parent's already-open authorized Sheets
    # transport and ContextVar. Spawn isolates process/socket/session state.
    workers = get_context("spawn")
    with workers.Manager() as manager:
        gate = Gate(manager.Lock(), manager.Value("d", 0.0), manager.Value("i", 0),
                    manager.Value("b", False), PACE)
        folders = []
        for index in range(len(accounts)):
            folder = parent / f"{stage}-{index}"
            folder.mkdir()
            folders.append(folder)
        try:
            with ProcessPoolExecutor(max_workers=2 if parallel else 1, mp_context=workers) as pool:
                completed = [
                    pool.submit(_download_worker, account, snapshot, folder, gate)
                    for account, folder in zip(accounts, folders)
                ]
                readings = [task.result() for task in completed]
        except Exception as exc:
            if gate.throttled.value or gate.temporary_errors.value >= 3:
                raise ReadCooldown("上游暫停練度讀取，本次未寫入；請稍後再試") from exc
            raise
        throttled = gate.throttled.value or gate.temporary_errors.value >= 3
        if gate.temporary_errors.value and not throttled:
            # A serial fallback is allowed only after the observed cooldown.
            time.sleep(max(0.0, gate.next_start.value - time.monotonic()))
    return readings, folders, time.perf_counter() - started, throttled


def prepare_parallel_reads(accounts, snapshot, staging, profile):
    """Return guarded reads, or None to use normal serial downloads before any writes."""
    if profile is None or len(accounts) != 2 or len(set(accounts)) != 2:
        return None
    try:
        readings, folders, seconds, throttled = _gather(accounts, snapshot, staging, True, "parallel")
        if throttled:
            raise ReadCooldown("上游暫停練度讀取，為避免繼續加重流量，本次未寫入；請稍後再執行")
        summaries = [
            check_download(account, snapshot, result, reasons, folder)
            for account, (result, reasons), folder in zip(accounts, readings, folders)
        ]
        observed = {s.guild: s.profile() for s in summaries}
        if observed != profile:
            raise ValueError("Speculative roster did not match verified profile")
        log_msg(f"nikke_parallel_read accepted elapsed={seconds:.3f}s")
        return {account: (result, folder) for account, (result, _), folder in zip(accounts, readings, folders)}
    except ReadCooldown:
        raise
    except Exception:
        # No speculative file can reach upload on any mismatch.
        log_msg("nikke_parallel_read rejected; normal serial read selected")
        return None


def _expected_historical_pair(raw, readings):
    def clean(value):
        return unicodedata.normalize("NFKC", str(value or "")).strip()

    try:
        expected = json.loads(raw)
    except (TypeError, ValueError):
        expected = None
    actual = [
        clean(item.get("nickname"))
        for result, _ in readings
        for item in result.outputs.get("failed_members", [])
    ]
    if (not isinstance(expected, list) or len(expected) != 2
            or not all(isinstance(name, str) and clean(name) for name in expected)
            or len(set(map(clean, expected))) != 2
            or sorted(map(clean, expected)) != sorted(actual)):
        raise ValueError("Read-only verification did not match the two previously approved misses")


def verify_parallel_read(save_local_profile=None, *, profile_only=False):
    """Use a same-snapshot serial reference and exact document equality. No writes."""
    from .nikke_pipeline import _resolve_accounts

    accounts = _resolve_accounts("all", None)
    if len(accounts) != 2 or len(set(accounts)) != 2:
        raise ValueError("Read-only verification requires two accounts")
    approved_profile = os.getenv(PROFILE_ENV, "")
    expected_names = os.getenv(EXPECTED_NAMES_ENV, "")
    if save_local_profile is not None:
        if os.getenv("GITHUB_ACTIONS") == "true":
            raise ValueError("Profiles may not be exported by Actions")
        if not approved_profile and not expected_names:
            raise ValueError("Private bootstrap requires the previously approved two names")
    snapshot = load_healthcheck_snapshot()
    with tempfile.TemporaryDirectory(prefix="nikke-read-verification-") as tmp:
        root = Path(tmp)
        summaries = []
        for parallel, stage in ([(True, "parallel")] if profile_only else [(False, "serial"), (True, "parallel")]):
            readings, dirs, seconds, throttled = _gather(accounts, snapshot, root, parallel, stage)
            if throttled:
                raise ReadCooldown("Read-only verification stopped on upstream errors")
            checked = [
                check_download(account, snapshot, result, reasons, folder)
                for account, (result, reasons), folder in zip(accounts, readings, dirs)
            ]
            if sorted(len(item.member_hashes) for item in checked) != [30, 32]:
                raise ValueError("Read-only verification must include all 62 expected payloads")
            if any(item.profile()["total"] != 32 for item in checked):
                raise ValueError("Unexpected roster count in read-only verification")
            if expected_names:
                _expected_historical_pair(expected_names, readings)
            print(f"nikke_read_only stage={stage} seconds={seconds:.3f} valid_members=62 rosters=2", flush=True)
            summaries.append(checked)
        if not profile_only and summaries[0] != summaries[1]:
            raise ValueError("Read-only parity mismatch: do not activate speculative reads")
        profile = {item.guild: item.profile() for item in summaries[0]}
        if approved_profile and parse_profile(approved_profile) != profile:
            raise ValueError("Read-only verification did not match the approved roster")
        if save_local_profile is not None:
            # Explicit private local output, never overwritten or printed.
            fd = os.open(save_local_profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(profile, handle, sort_keys=True)
        if profile_only:
            print("nikke_read_only valid_members=62 known_error_count=2 protected_profile_checked=" + str(bool(approved_profile)).lower(), flush=True)
        else:
            print("nikke_read_only exact_documents=62 exact_known_missing=2 parity=true", flush=True)


def verify_transport_ab(*, reverse=False):
    """Compare two read-only cohorts on the same host and one snapshot."""
    from .nikke_pipeline import _resolve_accounts

    accounts = _resolve_accounts("all", None)
    if len(accounts) != 2 or len(set(accounts)) != 2:
        raise ValueError("Transport verification requires two accounts")
    snapshot = load_healthcheck_snapshot()
    approved = parse_profile(os.getenv(PROFILE_ENV, ""))
    prior_names = os.getenv(EXPECTED_NAMES_ENV, "")
    if approved is None and not prior_names:
        raise ValueError("Transport verification requires the verified roster or known pair")
    stages = []
    order = [("playwright", "0"), ("httpx", "1")]
    if reverse:
        order.reverse()
    with tempfile.TemporaryDirectory(prefix="nikke-read-transport-") as tmp:
        for stage, switch in order:
            with patch.dict(os.environ, {"NIKKE_DIAGNOSTIC_HTTPX": switch, "NIKKE_LATENCY_TRACE": "1"}):
                readings, directories, elapsed, throttled = _gather(accounts, snapshot, Path(tmp), True, stage)
            if throttled:
                raise ReadCooldown("Transport verification stopped on upstream errors")
            checked = [
                check_download(account, snapshot, result, reasons, folder)
                for account, (result, reasons), folder in zip(accounts, readings, directories)
            ]
            if sorted(len(item.member_hashes) for item in checked) != [30, 32]:
                raise ValueError("Transport verification must include all expected payloads")
            if approved is not None and {s.guild: s.profile() for s in checked} != approved:
                raise ValueError("Transport data did not match verified profile")
            if prior_names:
                _expected_historical_pair(prior_names, readings)
            print(f"nikke_transport stage={stage} seconds={elapsed:.3f} valid_members=62", flush=True)
            stages.append(checked)
    if stages[0] != stages[1]:
        raise ValueError("Transport payloads not identical")
    print("nikke_transport exact_documents=62 exact_known_missing=2 parity=true", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only training parallel/serial verification")
    parser.add_argument("--verify", action="store_true", required=True)
    parser.add_argument("--save-local-profile", type=Path)
    parser.add_argument("--profile-only", action="store_true")
    parser.add_argument("--transport-ab", action="store_true")
    parser.add_argument("--transport-order-reverse", action="store_true")
    args = parser.parse_args()
    try:
        with patch.object(project_log, "log", lambda _line: None):
            if args.transport_ab:
                verify_transport_ab(reverse=args.transport_order_reverse)
            else:
                verify_parallel_read(args.save_local_profile, profile_only=args.profile_only)
    except Exception as exc:
        # No credential, guild, member, file ID or private observations in CI logs.
        print(f"nikke_read_only parity=false category={type(exc).__name__}", flush=True)
        raise SystemExit(1)
