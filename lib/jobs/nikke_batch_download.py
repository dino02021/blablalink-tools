# -*- coding: utf-8 -*-
"""Headless Nikke batch download job."""

from __future__ import annotations

import functools
from pathlib import Path
import time
from typing import Any, Dict, List, Tuple

from ..api import (
    build_character_details_path,
    fetch_union_info,
    fetch_guild_members,
    fetch_user_character_details,
    fetch_user_characters,
)
from ..constants import CHAR_DETAILS_DIR
from ..healthcheck_config import (
    HealthcheckSnapshot,
    build_download_context,
    ensure_healthcheck_snapshot_current,
    load_healthcheck_snapshot,
    validate_training_headers,
)
from ..google_sheets.auth import get_gspread_client
from ..google_sheets.workbook_metadata import initial_training_worksheets, open_training_workbook
from ..log import log_exc
from ..utils import load_session, run_with_session_context
from .moon_shadow_capture import capture_member
from .common import JobResult, resolve_account, run_coro_sync
from .nikke_timing import nikke_phase
from .nikke_upload import resolve_character_sheet_target
from .session_runtime import run_with_operation_browser


def _filter_checklist_items(
    checklist_items: List[Tuple[int, str]],
    name_codes: List[Any],
) -> List[Tuple[int, str]]:
    code_set: set[int] = set()
    for name_code in name_codes:
        try:
            code_set.add(int(name_code))
        except Exception:
            continue
    if not code_set:
        return []
    return [item for item in checklist_items if item[0] in code_set]


def _to_int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except Exception:
        return 0


def _build_user_character_lookup(user_characters: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    for item in user_characters:
        if not isinstance(item, dict):
            continue
        name_code = item.get("name_code")
        if name_code is None:
            continue
        grade = item.get("grade")
        core = item.get("core")
        lookup[str(name_code)] = {
            "grade": grade,
            "core": core,
            "breakthrough": _to_int_or_zero(grade) + _to_int_or_zero(core),
        }
    return lookup


async def _batch_download_with_ctx(
    ctx,
    checklist_items: List[Tuple[int, str]],
    function_id_targets: Dict[str, List[int | None]],
    healthcheck_snapshot: HealthcheckSnapshot,
    target_member_id: str | None = None,
    output_dir: Path | None = None,
    expected_member_route: tuple[str, str] | None = None,
    moon_shadow_union: str | None = None,
    collect_personal_stats: bool = False,
) -> Dict[str, Any]:
    if collect_personal_stats and (not expected_member_route or not target_member_id or output_dir is None):
        raise ValueError("Personal stats collection requires one pinned member route and a private output directory")
    with nikke_phase("lookup_download_account"):
        guild_id, _fetched_open_id, nikke_area_id = await fetch_union_info(ctx)
    target_guild_id = str(guild_id or "").strip()
    target_nikke_area_id = str(nikke_area_id or "").strip()
    if expected_member_route and target_guild_id != expected_member_route[0]:
        raise ValueError("Live alliance does not match the configured member route")
    if not target_guild_id or not target_nikke_area_id:
        return {"guild_id": "", "files": [], "ok_count": 0, "total_count": 0}
    try:
        target_sheet_id, _target_sheet_name = resolve_character_sheet_target(target_guild_id)
    except ValueError as exc:
        return {"guild_id": target_guild_id, "files": [], "ok_count": 0, "total_count": 0, "skip_reason": str(exc)}
    if expected_member_route and target_sheet_id != expected_member_route[1]:
        raise ValueError("Member training spreadsheet mapping changed")
    with nikke_phase("download_sheet_preflight"):
        spreadsheet = open_training_workbook(get_gspread_client(), target_sheet_id)
        ensure_healthcheck_snapshot_current(healthcheck_snapshot)
        worksheets = initial_training_worksheets(spreadsheet, fallback=False)
        header_fingerprint = validate_training_headers(
            spreadsheet, healthcheck_snapshot,
            **({"worksheets": worksheets} if worksheets is not None else {}),
        )
        healthcheck_context = build_download_context(healthcheck_snapshot, target_sheet_id, header_fingerprint)
    with nikke_phase("fetch_roster"):
        guild_id, members = await fetch_guild_members(
            ctx,
            guild_id=target_guild_id,
            nikke_area_id=target_nikke_area_id,
        )
    roster_observed_at = time.time_ns() // 1_000_000 if collect_personal_stats else None
    if not guild_id:
        return {"guild_id": "", "files": [], "ok_count": 0, "total_count": 0}

    target_id = str(target_member_id or "").strip()
    if target_id:
        members = [
            member for member in members
            if isinstance(member, dict)
            and str(member.get("member_id", "") or "").strip() == target_id
        ]
        if expected_member_route and (guild_id != target_guild_id or len(members) != 1):
            raise ValueError("Routed member is missing or ambiguous in the live alliance")
        if not members:
            return {
                "guild_id": guild_id,
                "files": [],
                "ok_count": 0,
                "total_count": 0,
                "skip_reason": "指定成員不在此聯盟",
            }

    shadow_rows = [] if not target_id and guild_id == moon_shadow_union else None
    personal_row = None
    created_files: List[str] = []
    failed_members: List[Dict[str, str]] = []
    skipped_members: List[Dict[str, str]] = []
    expected_members: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    ok_count = 0
    total_count = 0
    with nikke_phase("serial_members"):
        for member in members:
            if not isinstance(member, dict):
                raise ValueError("聯盟成員名單格式不完整，停止下載")
            nickname = str(member.get("nickname", "") or "").strip()
            member_id = str(member.get("member_id", "") or "").strip()
            if not nickname or not member_id:
                raise ValueError("聯盟成員名單缺少名稱或 Blabla ID，停止下載")
            outfile = (build_character_details_path(nickname) if output_dir is None
                       else build_character_details_path(nickname, output_dir))
            output_key = str(outfile).casefold()
            if member_id in seen_ids or output_key in seen_paths:
                raise ValueError("聯盟名單包含重複 ID 或資料檔名，停止下載")
            seen_ids.add(member_id)
            seen_paths.add(output_key)

            total_count += 1
            try:
                user_characters = await fetch_user_characters(
                    ctx,
                    intl_open_id=member_id,
                    nikke_area_id=target_nikke_area_id,
                )
            except Exception as exc:  # noqa: BLE001
                log_exc(exc)
                failed_members.append({"nickname": nickname, "member_id": member_id, "message": f"持有角色查詢失敗：{exc}"})
                continue
            if not user_characters:
                failed_members.append({"nickname": nickname, "member_id": member_id, "message": "無法取得持有角色資料"})
                continue
            name_codes = [item.get("name_code") for item in user_characters if isinstance(item, dict)]
            filtered = _filter_checklist_items(checklist_items, name_codes)
            if not filtered:
                skipped_members.append({"nickname": nickname, "member_id": member_id, "message": "未持有本次檢查角色"})
                continue
            user_character_lookup = _build_user_character_lookup(user_characters)

            try:
                is_downloaded = await fetch_user_character_details(
                    ctx,
                    filtered,
                    nickname,
                    intl_open_id=member_id,
                    nikke_area_id=target_nikke_area_id,
                    function_id_targets=function_id_targets,
                    user_character_lookup=user_character_lookup,
                    healthcheck_context=healthcheck_context,
                    **({"output_dir": output_dir} if output_dir is not None else {}),
            **({"moon_shadow_union": moon_shadow_union} if moon_shadow_union is not None else {}),
                )
            except Exception as exc:  # noqa: BLE001
                log_exc(exc)
                failed_members.append({"nickname": nickname, "member_id": member_id, "message": f"角色詳情下載失敗：{exc}"})
                continue
            if not is_downloaded:
                failed_members.append({"nickname": nickname, "member_id": member_id, "message": "角色詳情下載失敗或不完整"})
                continue
            if not outfile.exists():
                failed_members.append({"nickname": nickname, "member_id": member_id, "message": "下載完成後找不到資料檔"})
                continue
            if shadow_rows is not None or collect_personal_stats:
                captured = capture_member(
                    outfile, member_id, [str(code) for code, _ in filtered],
                    member.get("synchro_level"), time.time_ns() // 1_000_000,
                )
                if shadow_rows is not None:
                    shadow_rows.append(captured)
                if collect_personal_stats and captured is not None:
                    personal_row = {**captured, "rosterObservedAt": roster_observed_at}
            ok_count += 1
            created_files.append(outfile.name)
            expected_members.append({"nickname": nickname, "member_id": member_id, "expected_name_codes": [str(code) for code, _ in filtered]})

    return {
        "guild_id": guild_id,
        "files": created_files,
        "ok_count": ok_count,
        "total_count": total_count,
        "failed_members": failed_members,
        "skipped_members": skipped_members,
        "expected_members": expected_members,
        **({"_moon_shadow_rows": shadow_rows} if shadow_rows is not None else {}),
        **({"_personal_stats": personal_row} if collect_personal_stats else {}),
    }


def run_nikke_batch_download(
    account: str | None = None,
    function_id_targets: Dict[str, List[int | None]] | None = None,
    healthcheck_snapshot: HealthcheckSnapshot | None = None,
    target_member_id: str | None = None,
    *,
    output_dir: Path | None = None,
    session_runner=None,
    expected_member_route: tuple[str, str] | None = None,
    moon_shadow_union: str | None = None,
    collect_personal_stats: bool = False,
) -> JobResult:
    slug = resolve_account(account)
    artifact_dir = output_dir if output_dir is not None else CHAR_DETAILS_DIR
    if not slug:
        return JobResult(ok=False, message="缺少帳號")

    state = load_session(slug)
    if not state:
        return JobResult(ok=False, message="找不到登入 Session")

    try:
        snapshot = healthcheck_snapshot or load_healthcheck_snapshot()
        if function_id_targets is not None and function_id_targets != snapshot.function_id_targets:
            raise ValueError("下載詞條設定與共用健檢名單不同")
        handler = functools.partial(
            _batch_download_with_ctx,
            checklist_items=snapshot.checklist_items,
            function_id_targets=snapshot.function_id_targets,
            healthcheck_snapshot=snapshot,
            target_member_id=target_member_id,
            **({"expected_member_route": expected_member_route} if expected_member_route is not None else {}),
            **({"output_dir": output_dir} if output_dir is not None else {}),
            **({"moon_shadow_union": moon_shadow_union} if moon_shadow_union is not None else {}),
            **({"collect_personal_stats": True} if collect_personal_stats else {}),
        )
        if session_runner is not None:
            result = run_coro_sync(functools.partial(session_runner, state, handler))
        else:
            result = run_with_operation_browser(
                state, handler,
                fallback=lambda: run_coro_sync(functools.partial(run_with_session_context, state, handler)),
            )
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return JobResult(ok=False, message=str(exc))

    guild_id = str(result.get("guild_id", "") or "").strip()
    files = [str(item).strip() for item in result.get("files", []) if str(item).strip()]
    ok_count = int(result.get("ok_count", 0) or 0)
    total_count = int(result.get("total_count", 0) or 0)
    skipped_members = result.get("skipped_members", [])
    failed_members = result.get("failed_members", [])
    skipped_count = len(skipped_members)
    outputs = {"char_details_dir": str(artifact_dir), "guild_id": guild_id, "files": files,
               "failed_members": failed_members, "skipped_members": skipped_members,
               "expected_members": result.get("expected_members", []), "is_upload_ready": False}
    if "_moon_shadow_rows" in result:
        outputs["_moon_shadow_rows"] = result["_moon_shadow_rows"]
    stats = {"account": slug, "guild_id": guild_id, "ok_count": ok_count, "total_count": total_count,
             "skipped_count": skipped_count, "failed_count": max(len(failed_members), total_count - ok_count - skipped_count)}
    skip_reason = str(result.get("skip_reason", "") or "").strip()
    if skip_reason:
        return JobResult(ok=False, message=skip_reason, outputs={"guild_id": guild_id, "files": files, "skip_reason": skip_reason})

    if not guild_id:
        return JobResult(
            ok=False,
            message="找不到聯盟資訊",
            stats={"account": slug, "ok_count": ok_count, "total_count": total_count},
            outputs={"char_details_dir": str(artifact_dir), "files": files},
        )

    if total_count <= 0:
        return JobResult(
            ok=False,
            message="聯盟成員清單為空",
            stats={"account": slug, "guild_id": guild_id, "ok_count": ok_count, "total_count": total_count},
            outputs={"char_details_dir": str(artifact_dir), "guild_id": guild_id, "files": files},
        )

    if len(files) != ok_count or len(outputs["expected_members"]) != ok_count:
        return JobResult(ok=False, message="下載資料清單不一致，停止上傳", stats=stats, outputs=outputs)

    if collect_personal_stats and (ok_count != 1 or total_count != 1 or not result.get("_personal_stats")):
        return JobResult(ok=False, message="Verified personal stats or live synchro level missing", stats=stats)
    if collect_personal_stats:
        return JobResult(ok=True, message="Personal stats collected", stats=stats,
                         outputs={"_personal_stats": result["_personal_stats"]})

    outputs["is_upload_ready"] = ok_count > 0
    if stats["failed_count"]:
        names = "、".join(str(item.get("nickname", "")) for item in failed_members)
        return JobResult(
            ok=False, message=f"批次下載不完整 ({ok_count}/{total_count}，失敗 {stats['failed_count']}，正常略過 {skipped_count})" + (f"，失敗成員：{names}" if names else ""),
            stats=stats, outputs=outputs,
        )

    if ok_count == 0 and skipped_count == total_count:
        message = f"全部 {skipped_count} 名成員均未持有本次檢查角色，無需上傳"
        return JobResult(ok=False, message=message, stats=stats, outputs={**outputs, "skip_reason": message})

    if ok_count <= 0:
        return JobResult(
            ok=False,
            message="批次下載妮姬資料失敗",
            stats={"account": slug, "guild_id": guild_id, "ok_count": ok_count, "total_count": total_count},
            outputs={"char_details_dir": str(artifact_dir), "guild_id": guild_id, "files": files},
        )

    return JobResult(
        ok=True,
        message=f"批次下載妮姬資料成功 ({ok_count}/{total_count})",
        stats=stats,
        outputs=outputs,
    )


def collect_routed_personal_stats(
    *, account: str, member_id: str, expected_member_route: tuple[str, str],
    healthcheck_snapshot: HealthcheckSnapshot, session_runner=None,
):
    """Private collector adapter; caller must verify the request and route first."""
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="personal-stats-") as path:
        result = run_nikke_batch_download(
            account=account, healthcheck_snapshot=healthcheck_snapshot,
            target_member_id=member_id, expected_member_route=expected_member_route,
            output_dir=Path(path), session_runner=session_runner, collect_personal_stats=True,
        )
        return result.outputs.get("_personal_stats") if result.ok else None
