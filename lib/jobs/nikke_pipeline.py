# -*- coding: utf-8 -*-
"""Headless Nikke pipeline job for single or multiple accounts."""

from __future__ import annotations

import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, List

from ..constants import CHAR_DETAILS_TYPE
from ..data_store import load_sheets, load_union_account_map
from ..google_sheets.auth import reuse_gspread_client_for_operation
from ..healthcheck_config import load_healthcheck_snapshot
from ..log import log_msg
from .common import JobResult, resolve_account
from .nikke_batch_download import run_nikke_batch_download
from .nikke_parallel_read import PROFILE_ENV, ReadCooldown, parse_profile, prepare_parallel_reads
from .nikke_receipt import REPORT_STATES
from .moon_shadow_capture import MoonShadowTarget, enqueue_moon_shadow
from .moon_commit_target import MOON_BOOK, MoonCommitTarget, first_commit_observer
from .training_writer_fence import TrainingWriterCoordinator
from .nikke_timing import nikke_phase
from .nikke_upload import resolve_character_sheet_target, run_nikke_upload
from .session_runtime import reuse_browser_for_operation


def _clean_union_account_map(raw: Any) -> List[Dict[str, str]]:
    if not isinstance(raw, list):
        return []

    cleaned: List[Dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        union_id = str(item.get("union_id", "")).strip()
        username = str(item.get("username", "")).strip()
        if not union_id or not username:
            continue
        cleaned.append({"union_id": union_id, "username": username})
    return cleaned


def _parse_union_account_map_text(raw_text: str) -> List[Dict[str, str]]:
    try:
        raw = json.loads(raw_text)
    except Exception:
        return []
    return _clean_union_account_map(raw)


def _parse_union_account_map_base64(raw_text: str) -> List[Dict[str, str]]:
    try:
        decoded = base64.b64decode(raw_text.encode("utf-8"), validate=True).decode("utf-8")
    except Exception:
        return []
    return _parse_union_account_map_text(decoded)


def _load_union_account_map_from_env() -> List[Dict[str, str]]:
    raw_text = str(os.getenv("BLABLALINK_UNION_ACCOUNT_MAP_JSON", "")).strip()
    if not raw_text:
        return load_union_account_map()

    items = _parse_union_account_map_text(raw_text)
    if items:
        return items

    items = _parse_union_account_map_base64(raw_text)
    if items:
        return items

    return load_union_account_map()


def _resolve_accounts(scope: str, account: str | None) -> List[str]:
    scope_text = str(scope or "single").strip().lower() or "single"
    if scope_text == "single":
        slug = resolve_account(account)
        return [slug] if slug else []

    if scope_text != "all":
        return []

    items = _load_union_account_map_from_env()
    accounts: List[str] = []
    seen: set[str] = set()
    for item in items:
        username = str(item.get("username", "")).strip()
        if not username or username in seen:
            continue
        seen.add(username)
        accounts.append(username)
    return accounts


def _resolve_member_route(sheet_id: str) -> tuple[str, str]:
    """Resolve a trusted lookup's exact spreadsheet ID to one configured account."""
    sheets, _ = load_sheets()
    character_sheets = [row for row in sheets if str(row.get("type") or "").strip() == CHAR_DETAILS_TYPE]
    matching = [
        row for row in character_sheets if str(row.get("sheet_id") or "").strip() == sheet_id
    ]
    if len(matching) != 1:
        raise ValueError("Unknown or ambiguous member training spreadsheet")
    guild_id = str(matching[0].get("union_id") or "").strip()
    if not guild_id or sum(
        str(row.get("union_id") or "").strip() == guild_id for row in character_sheets
    ) != 1:
        raise ValueError("Ambiguous member training union mapping")

    mapping = _load_union_account_map_from_env()
    accounts = [row["username"] for row in mapping if row["union_id"] == guild_id]
    if len(accounts) != 1 or sum(row["username"] == accounts[0] for row in mapping) != 1:
        raise ValueError("Unknown or ambiguous member training account")
    return guild_id, accounts[0]


def _failure_entry(account: str, stage: str, result: JobResult | None = None, message: str | None = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "account": account,
        "stage": stage,
        "message": str(message if message is not None else (result.message if result else "")).strip(),
    }
    if result and result.stats:
        entry["stats"] = result.stats
    return entry


def _union_label(item: Dict[str, Any]) -> str:
    sheet_name = str(item.get("sheet_name", "") or "").strip()
    union_id = str(item.get("union_id", "") or item.get("guild_id", "") or "").strip()
    if sheet_name and union_id:
        return f"{sheet_name} ({union_id})"
    return sheet_name or union_id or "-"


def _build_pipeline_message(
    upload_ok_count: int,
    upload_total_count: int,
    union_summaries: List[Dict[str, Any]],
    failures: List[Dict[str, Any]],
    download_warnings: List[Dict[str, Any]],
    skipped: List[Dict[str, Any]],
) -> str:
    status = "完成" if failures else "成功"
    member_skipped_count = sum(int(item.get("skipped_count", 0) or 0) for item in union_summaries)
    skipped_text = f"，正常略過 {member_skipped_count}" if member_skipped_count else ""
    lines = [f"上傳妮姬資料{status} ({upload_ok_count}/{upload_total_count}{skipped_text})"]
    for item in union_summaries:
        details = []
        if item.get("download_failed_count"):
            details.append(f"下載失敗 {item['download_failed_count']}")
        if item.get("skipped_count"):
            details.append(f"正常略過 {item['skipped_count']}")
        suffix = "，" + "，".join(details) if details else ""
        lines.append(f"{_union_label(item)}: {item.get('ok_count', 0)}/{item.get('total_count', 0)}{suffix}")
    if download_warnings:
        lines.append("下載警告:")
        for item in download_warnings:
            failed_members = item.get("failed_members", [])
            names = "、".join(
                str(member.get("nickname", "")).strip()
                for member in failed_members
                if isinstance(member, dict) and str(member.get("nickname", "")).strip()
            )
            member_part = f"：{names}" if names else ""
            lines.append(f"- {_union_label(item)} / {item.get('account', '-')}: {item.get('message', '')}{member_part}")
    if failures:
        lines.append("失敗:")
        for item in failures:
            file_text = str(item.get("file", "") or "").strip()
            file_part = f" / {file_text}" if file_text else ""
            lines.append(
                f"- {_union_label(item)} / {item.get('account', '-')}{file_part}: {item.get('message', '')}"
            )
    if skipped:
        lines.append("跳過:")
        for item in skipped:
            lines.append(f"- {_union_label(item)} / {item.get('account', '-')}: {item.get('message', '')}")
    return "\n".join(lines)


def run_nikke_pipeline(
    scope: str = "single",
    account: str | None = None,
    target_member_id: str | None = None,
    *,
    target_member_sheet_id: str | None = None,
    require_training_report_receipt: bool = False,
    training_writer_coordinator: TrainingWriterCoordinator | None = None,
    moon_shadow_target: MoonShadowTarget | None = None,
    moon_commit_target: MoonCommitTarget | None = None,
) -> JobResult:
    with reuse_gspread_client_for_operation(), nikke_phase("complete_job"), ExitStack() as upload_scope:
        # Stage speculative data separately from legacy serial files and remove it
        # after all writes/ACKs. One failure invalidates the entire speculative set.
        target_sheet = str(target_member_sheet_id or "").strip()
        if require_training_report_receipt and not target_sheet:
            return JobResult(ok=False, message="A verified member spreadsheet is required for a report receipt")
        if target_sheet:
            if not str(target_member_id or "").strip() or (
                str(scope or "").strip().lower() != "all" or str(account or "").strip()
            ):
                return JobResult(ok=False, message="Member spreadsheet routing requires a member ID and no account override")
            try:
                union, slug = _resolve_member_route(target_sheet)
            except ValueError as exc:
                return JobResult(ok=False, message=str(exc))
            # Share Chromium, not the cookie contexts, across the two live checks.
            with reuse_browser_for_operation():
                return _run_nikke_pipeline(
                    "single", None, target_member_id, member_route=(union, slug, target_sheet),
                    require_training_report_receipt=require_training_report_receipt,
                    **({"training_writer_coordinator": training_writer_coordinator}
                       if training_writer_coordinator is not None else {}),
                )
        profile = parse_profile(os.getenv(PROFILE_ENV, ""))
        if profile is not None and str(scope or "").strip().lower() == "all" and not target_member_id:
            with tempfile.TemporaryDirectory(prefix="nikke-read-prefetch-") as tmp:
                return _run_nikke_pipeline(
                    scope, account, target_member_id, Path(tmp), profile, upload_scope=upload_scope,
                    **({"moon_shadow_target": moon_shadow_target} if moon_shadow_target is not None else {}),
                    **({"moon_commit_target": moon_commit_target} if moon_commit_target is not None else {}),
                    **({"training_writer_coordinator": training_writer_coordinator}
                       if training_writer_coordinator is not None else {}),
                )
        return _run_nikke_pipeline(
            scope, account, target_member_id,
            **({"moon_shadow_target": moon_shadow_target} if moon_shadow_target is not None else {}),
            **({"moon_commit_target": moon_commit_target} if moon_commit_target is not None else {}),
            **({"training_writer_coordinator": training_writer_coordinator}
               if training_writer_coordinator is not None else {}),
        )


def _run_nikke_pipeline(
    scope: str,
    account: str | None,
    target_member_id: str | None,
    staging: Path | None = None,
    profile=None,
    *,
    member_route: tuple[str, str, str] | None = None,
    upload_scope: ExitStack | None = None,
    require_training_report_receipt: bool = False,
    training_writer_coordinator: TrainingWriterCoordinator | None = None,
    moon_shadow_target: MoonShadowTarget | None = None,
    moon_commit_target: MoonCommitTarget | None = None,
) -> JobResult:
    scope_text = str(scope or "single").strip().lower() or "single"
    if scope_text not in {"single", "all"}:
        return JobResult(ok=False, message=f"Unsupported scope: {scope}")

    one_shot = moon_shadow_target is not None and moon_shadow_target.ready is not None
    if one_shot:
        if scope_text != "single" or account or target_member_id or member_route or staging is not None:
            return JobResult(ok=False, message="Moon one-shot requires its verified single-alliance route")
        try:
            mapped_union, mapped_account = _resolve_member_route(moon_shadow_target.spreadsheet_id)
        except ValueError:
            return JobResult(ok=False, message="Moon one-shot could not resolve a unique alliance")
        if mapped_union != moon_shadow_target.union_id or not moon_shadow_target.ready():
            return JobResult(ok=False, message="Moon one-shot route or empty snapshot table could not be verified")
        accounts = [mapped_account]
    else:
        accounts = [member_route[1]] if member_route else _resolve_accounts(scope_text, account)
    if not accounts:
        if scope_text == "all":
            return JobResult(ok=False, message="No accounts found in BLABLALINK_UNION_ACCOUNT_MAP_JSON")
        return JobResult(ok=False, message="Missing account")

    failures: List[Dict[str, Any]] = []
    download_warnings: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    union_summaries: List[Dict[str, Any]] = []
    ok_count = 0
    skipped_count = 0
    upload_ok_count = 0
    upload_total_count = 0
    report_state = None
    try:
        with nikke_phase("source_configuration"):
            snapshot = load_healthcheck_snapshot()
    except Exception as exc:
        return JobResult(ok=False, message=f"讀取共用健檢名單失敗: {exc}")

    shadow = moon_shadow_target if not target_member_id and not member_route else None
    receipt_target = moon_commit_target if not target_member_id and not member_route else None
    if receipt_target and shadow and receipt_target.union_id != shadow.union_id:
        return JobResult(ok=False, message="Private Moon capture routes disagree")
    capture_union = shadow.union_id if shadow else (receipt_target.union_id if receipt_target else None)
    require_receipt = bool(receipt_target and receipt_target.require_before_write)
    if require_receipt and (shadow is not None or scope_text not in ("single","all")
                            or len(accounts)!=(1 if scope_text=="single" else 2)):
        return JobResult(ok=False,message="The private receipt host needs the admitted original alliance scope")
    prefetched = None
    if staging is not None:
        try:
            with nikke_phase("speculative_download"):
                prefetched = prepare_parallel_reads(
                    accounts, snapshot, staging, profile,
                    **({"moon_shadow_union": capture_union} if capture_union is not None else {}),
                )
        except ReadCooldown as exc:
            return JobResult(ok=False, message=str(exc), outputs={"_summary_only": True})

    # The accepted staged files are isolated. Reuse only the browser process
    # that verifies each alliance just before its original upload, never its
    # cookies, context, workbook, write, or ACK. Legacy fallback is untouched.
    if prefetched is not None and upload_scope is not None:
        upload_scope.enter_context(reuse_browser_for_operation())

    for account_index, slug in enumerate(accounts, start=1):
        download_kwargs = {
            "account": slug,
            "healthcheck_snapshot": snapshot,
        }
        if str(target_member_id or "").strip():
            download_kwargs["target_member_id"] = str(target_member_id).strip()
        if capture_union is not None:
            download_kwargs["moon_shadow_union"] = capture_union
        if member_route:
            download_kwargs["expected_member_route"] = (member_route[0], member_route[2])
        staged_directory = None
        if prefetched is None:
            with nikke_phase("download", account_index):
                download_result = run_nikke_batch_download(**download_kwargs)
        else:
            download_result, staged_directory = prefetched[slug]
        shadow_rows = download_result.outputs.pop("_moon_shadow_rows", None) if capture_union is not None else None

        if member_route:
            # A routed job must positively prove the sole requested member. A
            # changed alliance, missing member, or partial result is a failure,
            # never a successful skip or an invitation to scan other accounts.
            expected_members = download_result.outputs.get("expected_members", [])
            if (
                not download_result.ok
                or str(download_result.outputs.get("guild_id") or "").strip() != member_route[0]
                or len(download_result.outputs.get("files") or []) != 1
                or not isinstance(expected_members, list)
                or len(expected_members) != 1
                or not isinstance(expected_members[0], dict)
                or str(expected_members[0].get("member_id") or "").strip() != str(target_member_id).strip()
                or (require_training_report_receipt and (
                    download_result.stats.get("ok_count") != 1
                    or download_result.stats.get("total_count") != 1
                    or download_result.stats.get("failed_count") != 0
                    or download_result.stats.get("skipped_count") != 0
                ))
            ):
                failures.append(_failure_entry(slug, "download", message="Routed member could not be verified in its configured alliance"))
                continue

        if one_shot:
            expected = download_result.outputs.get("expected_members")
            files = download_result.outputs.get("files")
            captured = {row.get("player") for row in shadow_rows if isinstance(row, dict)} if isinstance(shadow_rows, list) else set()
            expected_ids = {row.get("member_id") for row in expected if isinstance(row, dict)} if isinstance(expected, list) else set()
            if (not download_result.ok or str(download_result.outputs.get("guild_id") or "").strip() != shadow.union_id
                    or not isinstance(files, list) or len(files) != 32
                    or download_result.stats.get("ok_count") != 32 or download_result.stats.get("total_count") != 32
                    or any(download_result.stats.get(k, 0) != 0 for k in ("failed_count", "skipped_count"))
                    or not isinstance(expected, list) or len(expected) != 32 or len(expected_ids) != 32
                    or not isinstance(shadow_rows, list) or len(shadow_rows) != 32
                    or captured != expected_ids or any(not isinstance(i, str) or not i for i in captured)):
                return JobResult(ok=False, message="Moon one-shot held: source alliance or 32-member cohort did not match")

        if not download_result.ok and not download_result.outputs.get("is_upload_ready"):
            if download_result.outputs.get("skip_reason"):
                skipped_count += 1
                skipped.append({"account": slug, "union_id": download_result.outputs.get("guild_id", ""), "message": download_result.message})
                continue
            failed_members = download_result.outputs.get("failed_members", [])
            if failed_members:
                download_warnings.append({
                    "account": slug,
                    "union_id": download_result.outputs.get("guild_id", ""),
                    "message": download_result.message,
                    "failed_members": failed_members,
                })
                continue
            failures.append(_failure_entry(slug, "download", download_result))
            continue

        guild_id = str(download_result.outputs.get("guild_id", "") or "").strip()
        files = [
            str(item).strip()
            for item in (download_result.outputs.get("files", []) or [])
            if str(item).strip()
        ]

        try:
            target_sheet_id, target_sheet_name = resolve_character_sheet_target(guild_id)
        except ValueError as exc:
            if member_route:
                failures.append(_failure_entry(slug, "download", message="Member training spreadsheet mapping changed"))
                continue
            skipped_count += 1
            skipped.append({"account": slug, "union_id": guild_id, "message": str(exc)})
            continue

        if one_shot and target_sheet_id != shadow.spreadsheet_id:
            return JobResult(ok=False, message="Moon one-shot held: workbook mapping changed")

        if member_route and target_sheet_id != member_route[2]:
            failures.append(_failure_entry(slug, "download", message="Member training spreadsheet mapping changed"))
            continue

        if not download_result.ok:
            download_warnings.append({
                "account": slug,
                "union_id": guild_id,
                "sheet_name": target_sheet_name,
                "message": download_result.message,
                "failed_members": download_result.outputs.get("failed_members", []),
            })

        commit_observer = first_commit_observer(receipt_target,guild_id,target_sheet_id,download_result,shadow_rows)
        moon_scope = receipt_target is not None and (
            guild_id==receipt_target.union_id or target_sheet_id==MOON_BOOK
        )
        if require_receipt and (moon_scope or scope_text=="single") and commit_observer is None:
            if scope_text=="single":
                return JobResult(ok=False,message="The replacement did not obtain the admitted original Moon cohort")
            failures.append(_failure_entry(slug,"upload",message="The private Moon receipt was not admitted"))
            continue
        with nikke_phase("upload", account_index):
            upload_result = run_nikke_upload(
                account=slug, files=files, sheet_id=target_sheet_id, healthcheck_snapshot=snapshot,
                expected_members=download_result.outputs.get("expected_members"),
                **({"expected_union_id": member_route[0]} if member_route else
                   {"expected_union_id": shadow.union_id} if one_shot else
                   {"expected_union_id": guild_id} if commit_observer else {}),
                **({"moon_commit_observer": commit_observer} if commit_observer else {}),
                **({"require_training_report_receipt": True} if require_training_report_receipt else {}),
                **({"training_writer_coordinator": training_writer_coordinator}
                   if training_writer_coordinator is not None else {}),
                **({"input_dir": staged_directory,
                    "expected_roster": (guild_id, profile[guild_id]["roster_sha256"])}
                   if staged_directory is not None else {}),
            )
        if shadow is not None:
            verdict = enqueue_moon_shadow(shadow, guild_id, target_sheet_id, download_result, upload_result, shadow_rows)
            if verdict != "not_applicable":
                log_msg(f"moon_shadow_outbox status={verdict}")
            if one_shot and verdict != "queued":
                return JobResult(ok=False, message="Moon one-shot did not verify the D1 snapshot; do not repeat the legacy write")
        account_ok_count = int(upload_result.stats.get("ok_count", 0) or 0)
        account_total_count = max(int(upload_result.stats.get("total_count", 0) or 0),
                                  int(download_result.stats.get("total_count", 0) or 0))
        upload_ok_count += account_ok_count
        upload_total_count += account_total_count
        union_summaries.append(
            {
                "account": slug,
                "union_id": guild_id,
                "sheet_name": target_sheet_name,
                "ok_count": account_ok_count,
                "total_count": account_total_count,
                "download_failed_count": int(download_result.stats.get("failed_count", 0) or 0),
                "skipped_count": int(download_result.stats.get("skipped_count", 0) or 0),
            }
        )

        if upload_result.ok:
            if require_training_report_receipt:
                result_state = upload_result.outputs.get("_member_report_state")
                if (account_ok_count != 1 or account_total_count != 1
                        or upload_result.stats.get("total_count") != 1
                        or upload_result.stats.get("failed_count") != 0
                        or upload_result.outputs.get("sheet_id") != target_sheet_id
                        or not isinstance(result_state, str) or result_state not in REPORT_STATES):
                    failures.append(_failure_entry(slug, "upload", message="The member write or report receipt was incomplete"))
                    continue
                report_state = result_state
            ok_count += 1
            continue
        upload_failures = upload_result.outputs.get("failed_files", []) if upload_result.outputs else []
        if isinstance(upload_failures, list) and upload_failures:
            for item in upload_failures:
                if not isinstance(item, dict):
                    continue
                failures.append(
                    {
                        "account": slug,
                        "stage": "upload",
                        "union_id": guild_id,
                        "sheet_name": target_sheet_name,
                        "file": item.get("file", ""),
                        "nickname": item.get("nickname", ""),
                        "message": item.get("message", upload_result.message),
                    }
                )
        else:
            entry = _failure_entry(slug, "upload", upload_result)
            entry["union_id"] = guild_id
            entry["sheet_name"] = target_sheet_name
            failures.append(entry)

    failed_count = len(failures)
    summary = {
        "scope": scope_text,
        "total": len(accounts),
        "ok_count": ok_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "upload_ok_count": upload_ok_count,
        "upload_total_count": upload_total_count,
        "download_warning_count": len(download_warnings),
        "download_failed_member_count": sum(len(item.get("failed_members", [])) for item in download_warnings),
    }
    message = _build_pipeline_message(upload_ok_count, upload_total_count, union_summaries, failures, download_warnings, skipped)

    return JobResult(
        ok=failed_count == 0,
        message=message,
        stats=summary,
        outputs={"_summary_only": True, "unions": union_summaries, "failures": failures,
                 "download_warnings": download_warnings, "skipped": skipped,
                 **({"_member_report_state": report_state} if require_training_report_receipt and not failures else {})},
    )
