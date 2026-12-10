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
from .nikke_timing import capture_nikke_phases, nikke_phase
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


_PROFILE_ENDPOINTS = {
    "GetUserCharacters": "characters",
    "GetUserCharacterDetails": "details",
    "GetMyGuildInfo": "union",
    "GetGuildMembers": "roster",
}


def _report_request_profile(result, account_index, stage):
    profile = result.outputs.pop("_request_profile", None)
    if not profile:
        return
    for endpoint, (count, gate_seconds, remote_seconds) in sorted(profile.items()):
        log_msg(f"nikke_request stage={stage} account_index={account_index} endpoint={endpoint} "
                f"count={count} gate_s={gate_seconds:.3f} network_s={remote_seconds:.3f}")


_WORKER_PHASES = ("worker", "browser_session", "handler", "lookup_download_account",
                  "download_sheet_preflight", "fetch_roster", "serial_members")


def _report_worker_phases(result, account_index, stage):
    phases = result.outputs.pop("_worker_phases", None)
    if not phases:
        return
    for phase in _WORKER_PHASES:
        if phase in phases:
            log_msg(f"nikke_worker stage={stage} account_index={account_index} "
                    f"phase={phase} seconds={phases[phase]:.3f}")
    if "browser_session" in phases and "handler" in phases:
        overhead = max(0.0, phases["browser_session"] - phases["handler"])
        log_msg(f"nikke_worker stage={stage} account_index={account_index} "
                f"phase=browser_overhead seconds={overhead:.3f}")


class _ObservedRequests:
    def __init__(self, original, gate, reasons, profile=None):
        self.original = original
        self.gate = gate
        self.reasons = reasons
        self.profile = profile

    async def post(self, url, **kwargs):
        started = time.perf_counter() if self.profile is not None else 0
        await self.gate.acquire()
        sent = time.perf_counter() if self.profile is not None else 0
        try:
            response = await self.original.post(url, **kwargs)
        finally:
            if self.profile is not None:
                endpoint = _PROFILE_ENDPOINTS.get(url.rsplit("/", 1)[-1], "other")
                counters = self.profile.setdefault(endpoint, [0, 0.0, 0.0])
                counters[0] += 1
                counters[1] += sent - started
                counters[2] += time.perf_counter() - sent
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


def _download_worker(account, snapshot, output_dir, gate, moon_shadow_union=None):
    reasons = {}
    profile = {} if os.getenv("BLABLALINK_NIKKE_PHASE_LOG") == "1" else None
    phases = {} if profile is not None else None

    async def runner(state, handler):
        async def wrap(ctx):
            # Training download's session handler only uses the request API.
            class Context:
                request = _ObservedRequests(ctx.request, gate, reasons, profile)
            with nikke_phase("handler"):
                return await handler(Context())
        with nikke_phase("browser_session"):
            return await run_with_session_context(state, wrap)

    # Child processes are isolated. Keep speculative diagnostics out of public
    # Action logs; only the parent emits count/time/verdict records.
    with patch.object(project_log, "log", lambda _line: None), capture_nikke_phases(phases), nikke_phase("worker"):
        result = run_nikke_batch_download(
            account=account,
            healthcheck_snapshot=snapshot,
            output_dir=output_dir,
            session_runner=runner,
            **({"moon_shadow_union": moon_shadow_union} if moon_shadow_union is not None else {}),
        )
    if profile:
        result.outputs["_request_profile"] = profile
    if phases:
        result.outputs["_worker_phases"] = phases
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


def _gather(accounts, snapshot, parent, parallel, stage, moon_shadow_union=None):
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
                    pool.submit(_download_worker, account, snapshot, folder, gate,
                                *(() if moon_shadow_union is None else (moon_shadow_union,)))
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
    for index, (result, _) in enumerate(readings, 1):
        _report_request_profile(result, index, stage)
        _report_worker_phases(result, index, stage)
    return readings, folders, time.perf_counter() - started, throttled


def prepare_parallel_reads(accounts, snapshot, staging, profile, *, moon_shadow_union=None):
    """Return guarded reads, or None to use normal serial downloads before any writes."""
    if profile is None or len(accounts) != 2 or len(set(accounts)) != 2:
        return None
    try:
        readings, folders, seconds, throttled = _gather(
            accounts, snapshot, staging, True, "parallel",
            **({"moon_shadow_union": moon_shadow_union} if moon_shadow_union is not None else {}),
        )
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


def verify_parallel_read(save_local_profile=None):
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
        for parallel, stage in [(False, "serial"), (True, "parallel")]:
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
        if summaries[0] != summaries[1]:
            raise ValueError("Read-only parity mismatch: do not activate speculative reads")
        profile = {item.guild: item.profile() for item in summaries[0]}
        if approved_profile and parse_profile(approved_profile) != profile:
            raise ValueError("Read-only verification did not match the approved roster")
        if save_local_profile is not None:
            # Explicit private local output, never overwritten or printed.
            fd = os.open(save_local_profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(profile, handle, sort_keys=True)
        print("nikke_read_only exact_documents=62 exact_known_missing=2 parity=true", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only training parallel/serial verification")
    parser.add_argument("--verify", action="store_true", required=True)
    parser.add_argument("--save-local-profile", type=Path)
    args = parser.parse_args()
    try:
        with patch.object(project_log, "log", lambda _line: None):
            verify_parallel_read(args.save_local_profile)
    except Exception as exc:
        # No credential, guild, member, file ID or private observations in CI logs.
        print(f"nikke_read_only parity=false category={type(exc).__name__}", flush=True)
        raise SystemExit(1)
