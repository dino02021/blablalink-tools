# -*- coding: utf-8 -*-
"""Headless synchro upload job."""

from __future__ import annotations

import base64
import functools
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from gspread import Client, Spreadsheet
from gspread.exceptions import APIError
from gspread.utils import absolute_range_name, rowcol_to_a1

from ..api import fetch_guild_members
from ..data_store import load_union_account_map
from ..google_sheets.auth import get_gspread_client, reuse_gspread_client_for_operation
from ..log import log_exc, log_msg
from ..utils import load_session, run_with_session_context
from .common import JobResult, resolve_account, run_coro_sync
from .nikke_upload import resolve_character_sheet_target
from .roster_writer_fence import RosterWriterCoordinator, acquire_roster_grant
from .session_runtime import reuse_browser_for_operation, run_request_in_operation, run_with_operation_browser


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


def _parse_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except Exception:
        return None


def _exception_message(exc: Exception) -> str:
    return str(exc).strip() or repr(exc)


def _normalize_sync_members(members: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for item in members:
        if not isinstance(item, dict):
            continue
        nickname = str(item.get("nickname", "") or "").strip()
        if not nickname:
            continue
        level = _parse_int(item.get("synchro_level"))
        if level is None:
            continue
        normalized.append(
            {
                "nickname": nickname,
                "member_id": str(item.get("member_id", "") or "").strip(),
                "synchro_level": level,
            }
        )
    return normalized


def _last_data_row(a_values: List[Any], c_values: List[Any]) -> int:
    last_row = 1
    max_row = max(len(a_values), len(c_values))
    for row_idx in range(2, max_row + 1):
        name = str(a_values[row_idx - 1]).strip() if row_idx - 1 < len(a_values) else ""
        member_id = str(c_values[row_idx - 1]).strip() if row_idx - 1 < len(c_values) else ""
        if name or member_id:
            last_row = row_idx
    return last_row


def _character_sheet_start_row(ws: Any) -> int:
    return 4 if str(getattr(ws, "title", "")).strip() == "角色練度_變化" else 3


_SYNC_CELL_FIELDS = "data(rowData(values(userEnteredValue,formattedValue,textFormatRuns,chipRuns)))"


def _sync_read_params(titles: List[str], *, with_metadata: bool) -> Dict[str, Any]:
    sheet_fields = "sheetId,title,index,sheetType,gridProperties" if with_metadata else "sheetId"
    fields = f"sheets(properties({sheet_fields}),{_SYNC_CELL_FIELDS})"
    return {"ranges": [absolute_range_name(title) for title in titles], "fields": fields}


def _read_cells_from_snapshot(snapshot: Dict[str, Any]) -> Dict[int, List[List[Dict[str, Any]]]]:
    rows_by_sheet = {}
    for sheet in snapshot["sheets"]:
        (grid,) = sheet.get("data") or [{}]
        rows_by_sheet[sheet["properties"]["sheetId"]] = [row.get("values", []) for row in grid.get("rowData", [])]
    return rows_by_sheet


def _read_member_cells(spreadsheet: Any, sheets: List[Any]) -> Dict[int, List[List[Dict[str, Any]]]]:
    snapshot = spreadsheet.fetch_sheet_metadata(
        params=_sync_read_params([sheet.title for sheet in sheets], with_metadata=False)
    )
    return _read_cells_from_snapshot(snapshot)


class _SnapshotSpreadsheet(Spreadsheet):
    """Construct the write handle without repeating the metadata GET."""

    def __init__(self, client: Any, key: str, properties: Dict[str, Any]) -> None:
        self._initial_properties = properties
        super().__init__(client, {"id": key})

    def fetch_sheet_metadata(self, params: Any = None) -> Dict[str, Any]:
        if params is None and self._initial_properties is not None:
            properties = self._initial_properties
            self._initial_properties = None
            return {"properties": properties}
        return super().fetch_sheet_metadata(params)


@dataclass(frozen=True)
class _SyncSheet:
    spreadsheet: Spreadsheet
    title: str
    id: int
    row_count: int


def _prepare_sync_sheets(
    client: Any, sheet_id: str, worksheet_name: str, character_titles: List[str]
) -> Tuple[Any, Dict[str, Any], Optional[Dict[int, List[List[Dict[str, Any]]]]]]:
    titles = [worksheet_name, *character_titles]
    if isinstance(client, Client):
        # gspread 5 delegates request() through Client; 6 has an HTTPClient.
        transport = getattr(client, "http_client", client)
        spreadsheet = _SnapshotSpreadsheet(transport, sheet_id, {})
        try:
            snapshot = spreadsheet.fetch_sheet_metadata(params=_sync_read_params(titles, with_metadata=True))
        except APIError as exc:
            # An invalid range (including a missing required tab) takes the existing
            # metadata/validation path so its diagnostics and no-write behavior stay intact.
            if exc.response.status_code not in (400, 404, 403):
                raise
        else:
            sheets = {row["properties"]["title"]: row["properties"] for row in snapshot["sheets"]}
            if all(title in sheets and "gridProperties" in sheets[title] for title in titles):
                worksheets = {
                    title: _SyncSheet(spreadsheet, title, sheets[title]["sheetId"], sheets[title]["gridProperties"]["rowCount"])
                    for title in titles
                }
                return worksheets[worksheet_name], worksheets, _read_cells_from_snapshot(snapshot)

    spreadsheet = client.open_by_key(sheet_id)
    ws = spreadsheet.worksheet(worksheet_name)
    return ws, {candidate.title: candidate for candidate in spreadsheet.worksheets()}, None


def _displayed_rows(rows: List[List[Dict[str, Any]]]) -> List[List[str]]:
    return [[cell.get("formattedValue", "") for cell in row] for row in rows]


def _row_value_update(sheet: Any, row: int, start: int, values: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "updateCells": {
            "start": {"sheetId": sheet.id, "rowIndex": row - 1, "columnIndex": start},
            "rows": [{"values": [{"userEnteredValue": value} if value else {} for value in values]}],
            "fields": "userEnteredValue",
        }
    }


def _plan_row_value_changes(
    sheet: Any, row: int, current: List[Dict[str, Any]], desired: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    original = [cell.get("userEnteredValue", {}) for cell in current]
    width = max(len(original), len(desired))
    original += [{}] * (width - len(original))
    desired = desired + [{}] * (width - len(desired))
    changed_columns = [column for column in range(width) if original[column] != desired[column]]
    if not changed_columns:
        return []

    start, end = changed_columns[0], changed_columns[-1] + 1
    requests = []
    for column in range(start, min(end, len(current))):
        cell = current[column]
        if not (cell.get("textFormatRuns") or cell.get("chipRuns")):
            continue
        # Sheets erases inline formatting and chips when it writes a value.
        if original[column] != desired[column]:
            address = rowcol_to_a1(row, column + 1)
            raise ValueError(f"{sheet.title} {address} 含有局部文字格式或智慧方塊，無法在保留格式下改寫")
        if original[start:column] != desired[start:column]:
            requests.append(_row_value_update(sheet, row, start, desired[start:column]))
        start = column + 1

    if original[start:end] != desired[start:end]:
        requests.append(_row_value_update(sheet, row, start, desired[start:end]))
    return requests


def _plan_member_row_compaction(
    sheet: Any,
    rows: List[List[Dict[str, Any]]],
    start_row: int,
    source_last_row: int,
    source_rows: List[int],
    member_fields: List[Dict[int, Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Plan value changes from the original cells, leaving row formatting in place."""
    final_last_row = start_row + len(member_fields) - 1
    if final_last_row > sheet.row_count:
        raise ValueError(f"{sheet.title or '成員名單'} 現有資料列不足，停止同步；不會自動新增列")
    source_last_row = min(source_last_row, sheet.row_count)
    if any(row < start_row or row > source_last_row for row in source_rows):
        raise ValueError("角色練度來源列無法對應，停止同步以保留原資料")

    requests: List[Dict[str, Any]] = []
    additions: List[Dict[str, Any]] = []
    for offset, row in enumerate(range(start_row, max(source_last_row, final_last_row) + 1)):
        current = rows[row - 1] if row <= len(rows) else []
        retained = offset < len(source_rows)
        desired = []
        if retained and source_rows[offset] <= len(rows):
            desired = [cell.get("userEnteredValue", {}) for cell in rows[source_rows[offset] - 1]]
        if row <= final_last_row:
            for column, value in member_fields[offset].items():
                desired.extend({} for _ in range(column + 1 - len(desired)))
                desired[column] = value

        if not retained and row <= final_last_row:
            requests.extend(_plan_row_value_changes(sheet, row, current, []))
            additions.extend(_plan_row_value_changes(sheet, row, [], desired))
        else:
            requests.extend(_plan_row_value_changes(sheet, row, current, desired))
    return requests, additions


def _is_training_row_empty(raw_values: List[List[Any]], row: int) -> bool:
    if row > len(raw_values):
        return True
    return not any(str(value).strip() for value in raw_values[row - 1])


def _character_source_rows(
    raw_values: List[List[Any]],
    member_entries: List[Tuple[Optional[int], Dict[str, Any]]],
    member_names: List[Any],
    start_row: int,
    row_count: int,
) -> List[int]:
    name_to_rows: Dict[str, List[int]] = {}
    for row_idx, row in enumerate(raw_values, start=1):
        name = str(row[0]).strip() if row else ""
        if row_idx >= start_row and name:
            name_to_rows.setdefault(name, []).append(row_idx)

    retained_entries = [(row, member) for row, member in member_entries if row is not None]
    source_rows: List[Optional[int]] = [None] * len(retained_entries)
    used_rows: set[int] = set()
    for offset, (member_row, member) in enumerate(retained_entries):
        old_name = str(member_names[member_row - 1]).strip()
        aliases = {old_name, str(member["nickname"])} - {""}
        aligned_row = start_row + member_row - 2
        candidates = {row for name in aliases for row in name_to_rows.get(name, []) if row not in used_rows}
        source_row: Optional[int] = None
        if aligned_row in candidates:
            source_row = aligned_row
        elif len(candidates) == 1:
            source_row = candidates.pop()
        elif candidates:
            raise ValueError("角色練度同名來源列不明確，停止同步以保留原資料")
        if source_row is not None:
            source_rows[offset] = source_row
            used_rows.add(source_row)

    # The member sheet can already contain a new name while training sheets
    # still contain an older alias. Their original row offsets remain the
    # identity link; a missing display-name match is not a missing member row.
    original_names = {str(name).strip() for name in member_names[1:] if str(name).strip()}
    for offset, (member_row, member) in enumerate(retained_entries):
        if source_rows[offset] is not None:
            continue
        aligned_row = start_row + member_row - 2
        if aligned_row > row_count or aligned_row in used_rows:
            continue
        aligned_name = str(raw_values[aligned_row - 1][0]).strip() if aligned_row <= len(raw_values) and raw_values[aligned_row - 1] else ""
        if aligned_name and aligned_name in original_names:
            raise ValueError("角色練度原列屬於其他成員，停止同步以保留原資料")
        source_rows[offset] = aligned_row
        used_rows.add(aligned_row)

    for offset, source_row in enumerate(source_rows):
        if source_row is not None:
            continue
        for row_idx in range(start_row, min(len(raw_values), row_count) + 1):
            if row_idx in used_rows or _is_training_row_empty(raw_values, row_idx):
                continue
            name = str(raw_values[row_idx - 1][0]).strip() if raw_values[row_idx - 1] else ""
            if name not in original_names:
                raise ValueError("角色練度仍有無法辨識的原資料，停止同步以免清除")
        empty_row = next(
            (row for row in range(start_row, row_count + 1) if row not in used_rows and _is_training_row_empty(raw_values, row)),
            None,
        )
        if empty_row is None:
            raise ValueError("角色練度缺少可用的原資料列，停止同步；不會自動新增列")
        source_rows[offset] = empty_row
        used_rows.add(empty_row)
    return [row for row in source_rows if row is not None]


def _strict_character_sources(raw_values, member_entries, a_values, c_values, start_row):
    # The previous roster has verified unique name-to-ID bindings. Resolve
    # against that roster only; never against the arriving member's nickname.
    known_names = {str(name).strip() for name, member_id in zip(a_values[1:], c_values[1:])
                   if str(member_id).strip()}
    rows_by_old_name = {}
    for idx in range(start_row, len(raw_values) + 1):
        if _is_training_row_empty(raw_values, idx):
            continue
        name = str(raw_values[idx - 1][0]).strip() if raw_values[idx - 1] else ""
        if name not in known_names or name in rows_by_old_name:
            raise ValueError("Roster sync cannot verify the identity of an existing training row")
        rows_by_old_name[name] = idx

    sources = []
    for old_row, _ in member_entries:
        if old_row is None:
            continue
        idx = rows_by_old_name.get(str(a_values[old_row - 1]).strip())
        if idx is None:
            idx = start_row + old_row - 2
            if not _is_training_row_empty(raw_values, idx):
                raise ValueError("Missing training identity does not imply a departed member")
        sources.append(idx)
    return sources


def _sync_member_levels_to_worksheet(
    ws: Any,
    members: List[Dict[str, Any]],
    character_sheets: Optional[List[Any]] = None,
    *,
    cells_by_sheet: Optional[Dict[int, List[List[Dict[str, Any]]]]] = None,
    roster_writer_coordinator: RosterWriterCoordinator | None = None,
    alliance_id: str = "",
) -> Dict[str, int]:
    sync_members = _normalize_sync_members(members)
    total_count = len(sync_members)
    if total_count == 0:
        return {"matched_count": 0, "appended_count": 0, "updated_count": 0, "total_count": 0}
    if total_count != len(members):
        raise ValueError("成員名單資料不完整，停止同步以免誤移除仍在聯盟的成員")
    member_ids = [member["member_id"] for member in sync_members if member["member_id"]]
    strict_roster = roster_writer_coordinator is not None
    if strict_roster and (
        len(member_ids) != total_count or total_count > 32
        or len({m["nickname"] for m in sync_members}) != total_count
    ):
        raise ValueError("Managed roster requires bounded, uniquely identified members")
    if len(member_ids) != len(set(member_ids)):
        raise ValueError("成員名單包含重複 Blabla ID，停止同步")

    # Read all sources together so overlapping moves always use the original values.
    character_sheets = character_sheets or []
    if cells_by_sheet is None:
        cells_by_sheet = _read_member_cells(ws.spreadsheet, [ws, *character_sheets])
    member_cells = cells_by_sheet[ws.id]
    member_values = _displayed_rows(member_cells)
    a_values = [row[0] if row else "" for row in member_values]
    c_values = [row[2] if len(row) > 2 else "" for row in member_values]
    data_last_row = _last_data_row(a_values, c_values)
    existing_name_to_row: Dict[str, int] = {}
    existing_member_id_to_row: Dict[str, int] = {}
    for row_idx in range(2, (len(member_values) if strict_roster else data_last_row) + 1):
        name = str(a_values[row_idx - 1]).strip()
        member_id = str(c_values[row_idx - 1]).strip()
        if strict_roster and (
            bool(name) != bool(member_id)
            or (not name and not _is_training_row_empty(member_values, row_idx))
            or (member_id and member_id in existing_member_id_to_row)
            or (name and name in existing_name_to_row)
        ):
            raise ValueError("Managed roster cannot identify every occupied existing member row")
        if name:
            existing_name_to_row.setdefault(name, row_idx)
        if member_id:
            existing_member_id_to_row.setdefault(member_id, row_idx)

    matched_members_by_row: Dict[int, Dict[str, Any]] = {}
    unmatched_members: List[Dict[str, Any]] = []
    for member in sync_members:
        member_id = member["member_id"]
        row_idx = existing_member_id_to_row.get(member_id) if member_id else None
        if row_idx is None and not strict_roster:
            row_idx = existing_name_to_row.get(member["nickname"])
        if row_idx is not None and row_idx not in matched_members_by_row:
            matched_members_by_row[row_idx] = member
        else:
            unmatched_members.append(member)

    member_entries: List[Tuple[Optional[int], Dict[str, Any]]] = [
        (row, matched_members_by_row[row]) for row in sorted(matched_members_by_row)
    ]
    member_entries.extend((None, member) for member in unmatched_members)
    source_rows = [row for row, _member in member_entries if row is not None]
    roster_fields = []
    for source_row, member in member_entries:
        fields = {1: {"numberValue": member["synchro_level"]}}
        if source_row is None or member["member_id"]:
            fields[0] = {"stringValue": member["nickname"]}
            fields[2] = {"stringValue": member["member_id"]}
        roster_fields.append(fields)
    requests, additions = _plan_member_row_compaction(ws, member_cells, 2, data_last_row, source_rows, roster_fields)

    training_fields = [{0: {"stringValue": member["nickname"]}} for _, member in member_entries]
    for sheet in character_sheets:
        sheet_cells = cells_by_sheet[sheet.id]
        raw_values = _displayed_rows(sheet_cells)
        start_row = _character_sheet_start_row(sheet)
        source_last_row = max(start_row + data_last_row - 2, len(raw_values))
        character_rows = (
            _strict_character_sources(raw_values, member_entries, a_values, c_values, start_row)
            if strict_roster else
            _character_source_rows(raw_values, member_entries, a_values, start_row, sheet.row_count)
        )
        source_last_row = max(source_last_row, max(character_rows, default=start_row - 1))
        changes, new_members = _plan_member_row_compaction(
            sheet, sheet_cells, start_row, source_last_row, character_rows, training_fields
        )
        requests.extend(changes)
        additions.extend(new_members)

    if requests or additions:
        grant = None
        if roster_writer_coordinator is not None:
            grant = acquire_roster_grant(
                roster_writer_coordinator, spreadsheet_id=ws.spreadsheet.id,
                alliance_id=alliance_id, member_ids=member_ids,
            )
            if _read_member_cells(ws.spreadsheet, [ws, *character_sheets]) != cells_by_sheet:
                raise RuntimeError("Roster or training rows changed after admission; reconcile before retrying")
        ws.spreadsheet.batch_update({"requests": requests + additions})
        if grant is not None and roster_writer_coordinator.record_roster_written(grant) is not True:
            raise RuntimeError("Roster commit is not confirmed for the current revision")
    matched_count = len(matched_members_by_row)
    appended_count = len(unmatched_members)
    return {
        "matched_count": matched_count,
        "appended_count": appended_count,
        "updated_count": matched_count + appended_count,
        "total_count": total_count,
    }


def _is_soft_skip_result(result: JobResult) -> bool:
    return str(result.message or "").strip() in {"找不到工會資訊", "找不到聯盟資訊"}


def _failure_entry(account: str, result: JobResult) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "account": account,
        "message": str(result.message or "").strip(),
    }
    if result.stats:
        entry["stats"] = result.stats
    return entry


def _is_valid_sync_success(result: JobResult) -> bool:
    return result.ok and bool(result.stats)


def _union_label(item: Dict[str, Any]) -> str:
    sheet_name = str(item.get("sheet_name", "") or "").strip()
    union_id = str(item.get("union_id", "") or "").strip()
    if sheet_name and union_id:
        return f"{sheet_name} ({union_id})"
    return sheet_name or union_id or "-"


def _build_sync_message(
    updated_count: int,
    total_count: int,
    union_summaries: List[Dict[str, Any]],
    failures: List[Dict[str, Any]],
    skipped: List[Dict[str, Any]],
) -> str:
    status = "完成" if failures or skipped else "成功"
    lines = [f"上傳同步{status} ({updated_count}/{total_count})"]
    for item in union_summaries:
        lines.append(f"{_union_label(item)}: {item.get('updated_count', 0)}/{item.get('total_count', 0)}")
    if failures:
        lines.append("失敗:")
        for item in failures:
            lines.append(f"- {_union_label(item)} / {item.get('account', '-')}: {item.get('message', '')}")
    if skipped:
        lines.append("跳過:")
        for item in skipped:
            lines.append(f"- {item.get('account', '-')}: {item.get('message', '')}")
    return "\n".join(lines)


@functools.lru_cache(maxsize=1)
def _prepare_sync_browser_fallback() -> None:
    # The hosted direct-request path skips browser files by design. Preserve
    # the old browser path whenever transport or roster confidence is low.
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)


def _fetch_sync_roster(state: Dict[str, Any], slug: str):
    fallback = lambda: run_coro_sync(functools.partial(run_with_session_context, state, fetch_guild_members))
    if os.getenv("BLABLALINK_SYNC_DIRECT_REQUEST") != "1":
        return run_with_operation_browser(state, fetch_guild_members, fallback=fallback)
    expected = {
        row["union_id"] for row in _load_union_account_map_from_env() if row["username"] == slug
    }
    if len(expected) == 1:
        try:
            union_id, members = run_request_in_operation(state, fetch_guild_members)
            if str(union_id).strip() in expected and isinstance(members, list) and len(members) == 32:
                normalized = _normalize_sync_members(members)
                ids = {m["member_id"] for m in normalized}
                if len(normalized) == len(ids) == 32 and "" not in ids:
                    log_msg("sync roster transport=direct")
                    return union_id, members
        except Exception as exc:
            log_exc(exc)
    log_msg("sync roster transport=browser-fallback")
    _prepare_sync_browser_fallback()
    return run_with_operation_browser(state, fetch_guild_members, fallback=fallback)


def _run_sync_upload_single(account: str | None = None, worksheet_name: str = "成員名稱", *, roster_writer_coordinator: RosterWriterCoordinator | None = None) -> JobResult:
    slug = resolve_account(account)
    if not slug:
        return JobResult(ok=False, message="無法解析帳號")

    state = load_session(slug)
    if not state:
        return JobResult(ok=False, message="找不到對應的 Session")

    try:
        game_started = time.perf_counter()
        guild_id, members = _fetch_sync_roster(state, slug)
        log_msg(f"sync stage=game_read seconds={time.perf_counter()-game_started:.3f}")
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return JobResult(ok=False, message=_exception_message(exc))

    if not guild_id:
        return JobResult(ok=False, message="找不到工會資訊")
    if not isinstance(members, list) or not members:
        return JobResult(ok=False, message="找不到成員資訊")

    sync_members = _normalize_sync_members(members)
    total_count = len(sync_members)
    if total_count == 0:
        return JobResult(ok=False, message="沒有符合條件的成員等級資料")

    try:
        sheet_id, sheet_name = resolve_character_sheet_target(guild_id)
    except ValueError as exc:
        return JobResult(ok=True, message=f"試算表找不到: {str(exc)}")

    try:
        sheets_started = time.perf_counter()
        client = get_gspread_client()
        character_titles = [
            "角色練度_電擊", "角色練度_水冷", "角色練度_燃燒",
            "角色練度_風壓", "角色練度_鐵甲", "角色練度_變化",
        ]
        ws, sheets_by_title, cells_by_sheet = _prepare_sync_sheets(client, sheet_id, worksheet_name, character_titles)
        missing_titles = [title for title in character_titles if title not in sheets_by_title]
        if missing_titles:
            raise ValueError(f"缺少角色練度工作表，停止同步：{'、'.join(missing_titles)}")
        character_sheets = [sheets_by_title[title] for title in character_titles]
        if roster_writer_coordinator is not None and ws.spreadsheet.id != sheet_id:
            raise RuntimeError("Roster writer target changed after routing")
        stats = _sync_member_levels_to_worksheet(
            ws,
            members,
            character_sheets=character_sheets,
            cells_by_sheet=cells_by_sheet,
            **({"roster_writer_coordinator": roster_writer_coordinator, "alliance_id": guild_id}
               if roster_writer_coordinator is not None else {}),
        )
        log_msg(f"sync stage=sheet_sync seconds={time.perf_counter()-sheets_started:.3f}")
        updated_count = int(stats["updated_count"])
        matched_count = int(stats["matched_count"])
        appended_count = int(stats["appended_count"])
        total_count = int(stats["total_count"])

        if updated_count == 0:
            return JobResult(ok=False, message="沒有符合的成員名稱或 member_id")
    except PermissionError as exc:
        log_exc(exc)
        target = f"{sheet_name} ({sheet_id})" if sheet_name else sheet_id
        return JobResult(
            ok=False,
            message=f"無法存取試算表 {target}：Google 服務帳號沒有權限",
            outputs={"sheet_id": sheet_id, "sheet_name": sheet_name, "union_id": guild_id},
        )
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return JobResult(ok=False, message=_exception_message(exc))

    return JobResult(
        ok=True,
        message=f"上傳完成 ({updated_count}/{total_count}, 新增 {appended_count})",
        stats={
            "account": slug,
            "matched_count": matched_count,
            "appended_count": appended_count,
            "updated_count": updated_count,
            "total_count": total_count,
        },
        outputs={"sheet_id": sheet_id, "sheet_name": sheet_name, "worksheet_name": worksheet_name, "union_id": guild_id},
    )


def run_sync_upload(
    account: str | None = None,
    worksheet_name: str = "成員名稱",
    scope: str = "single",
) -> JobResult:
    scope_text = str(scope or "single").strip().lower() or "single"
    if scope_text not in {"single", "all"}:
        return JobResult(ok=False, message=f"Unsupported scope: {scope}")

    accounts = _resolve_accounts(scope_text, account)
    if not accounts:
        if scope_text == "all":
            return JobResult(ok=False, message="No accounts found in BLABLALINK_UNION_ACCOUNT_MAP_JSON")
        return JobResult(ok=False, message="Missing account")

    if scope_text == "single":
        try:
            result = _run_sync_upload_single(account=accounts[0], worksheet_name=worksheet_name)
        except Exception as exc:  # noqa: BLE001
            log_exc(exc)
            return JobResult(ok=False, message=_exception_message(exc))
        if result.ok and not _is_valid_sync_success(result):
            return JobResult(ok=False, message=result.message, stats=result.stats, outputs=result.outputs)
        return result

    with reuse_browser_for_operation(), reuse_gspread_client_for_operation():
        return _run_all_sync_accounts(accounts, worksheet_name, scope_text)


def _run_all_sync_accounts(accounts: List[str], worksheet_name: str, scope_text: str) -> JobResult:
    failures: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    union_summaries: List[Dict[str, Any]] = []
    ok_count = 0
    skipped_count = 0
    updated_count = 0
    total_count = 0

    for slug in accounts:
        try:
            result = _run_sync_upload_single(account=slug, worksheet_name=worksheet_name)
        except Exception as exc:  # noqa: BLE001
            log_exc(exc)
            failures.append({"account": slug, "message": _exception_message(exc)})
            continue

        if _is_valid_sync_success(result):
            ok_count += 1
            account_updated_count = int(result.stats.get("updated_count", 0) or 0)
            account_total_count = int(result.stats.get("total_count", 0) or 0)
            updated_count += account_updated_count
            total_count += account_total_count
            union_summaries.append(
                {
                    "account": slug,
                    "union_id": result.outputs.get("union_id", ""),
                    "sheet_name": result.outputs.get("sheet_name", ""),
                    "updated_count": account_updated_count,
                    "total_count": account_total_count,
                }
            )
        elif _is_soft_skip_result(result):
            skipped_count += 1
            skipped.append({"account": slug, "message": str(result.message or "").strip()})
        else:
            entry = _failure_entry(slug, result)
            entry["union_id"] = result.outputs.get("union_id", "")
            entry["sheet_name"] = result.outputs.get("sheet_name", "")
            failures.append(entry)

    failed_count = len(failures)
    summary = {
        "scope": scope_text,
        "total": len(accounts),
        "ok_count": ok_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "updated_count": updated_count,
        "total_count": total_count,
    }
    message = _build_sync_message(updated_count, total_count, union_summaries, failures, skipped)

    return JobResult(
        ok=failed_count == 0 and skipped_count == 0,
        message=message,
        stats=summary,
        outputs={"_summary_only": True, "unions": union_summaries, "failures": failures, "skipped": skipped},
    )
