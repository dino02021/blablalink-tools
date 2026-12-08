# -*- coding: utf-8 -*-
"""Headless union raid pipeline job for single or multiple accounts."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from contextlib import contextmanager
from time import perf_counter
from typing import Any, Dict, List

from ..constants import UNION_WEB_APP_URL
from ..data_store import load_union_account_map
from ..log import log_exc
from .common import JobResult, resolve_account
from .nikke_upload import resolve_character_sheet_target
from .union_raid_download import run_union_raid_download
from .union_raid_session import reuse_raid_browser
from ..google_sheets.auth import reuse_gspread_client_for_operation
from .union_raid_upload import resolve_latest_union_upload_month, run_union_raid_upload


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
        requested = str(account or "").strip()
        # A verified union identifier is safe to put in a public Actions
        # dispatch, unlike the real login name stored in the private map.
        if requested.startswith("union:"):
            union_id = requested[len("union:"):]
            if not re.fullmatch(r"[0-9]+", union_id):
                return []
            matches = {
                str(item.get("username", "") or "").strip()
                for item in _load_union_account_map_from_env()
                if str(item.get("union_id", "") or "").strip() == union_id
            }
            matches.discard("")
            return list(matches) if len(matches) == 1 else []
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


def _serialize_result(result: JobResult) -> Dict[str, Any]:
    return {
        "ok": result.ok,
        "message": result.message,
        "stats": result.stats,
        "outputs": result.outputs,
    }


def _union_label(item: Dict[str, Any]) -> str:
    sheet_name = str(item.get("sheet_name", "") or "").strip()
    union_id = str(item.get("union_id", "") or "").strip()
    if sheet_name and union_id:
        return f"{sheet_name} ({union_id})"
    return sheet_name or union_id or "-"


def _resolve_account_union_meta(account: str) -> Dict[str, str]:
    union_id = ""
    for item in _load_union_account_map_from_env():
        if str(item.get("username", "") or "").strip() == account:
            union_id = str(item.get("union_id", "") or "").strip()
            break

    sheet_name = ""
    if union_id:
        try:
            _sheet_id, sheet_name = resolve_character_sheet_target(union_id)
        except Exception:
            sheet_name = ""
    return {"union_id": union_id, "sheet_name": sheet_name}


def _failure_entry(
    account: str,
    stage: str,
    message: str,
    union_id: str = "",
    sheet_name: str = "",
) -> Dict[str, Any]:
    return {
        "account": account,
        "stage": stage,
        "union_id": union_id,
        "sheet_name": sheet_name,
        "message": str(message or "").strip(),
    }


def _build_pipeline_message(
    ok_count: int,
    total_count: int,
    union_summaries: List[Dict[str, Any]],
    failures: List[Dict[str, Any]],
) -> str:
    status = "完成" if failures else "成功"
    lines = [f"聯盟突襲流程{status} ({ok_count}/{total_count})"]
    for item in union_summaries:
        lines.append(f"{_union_label(item)}: {item.get('message', '成功')}")
    if failures:
        lines.append("失敗:")
        for item in failures:
            lines.append(
                f"- {_union_label(item)} / {item.get('account', '-')} / {item.get('stage', '-')}: {item.get('message', '')}"
            )
    return "\n".join(lines)


def _is_union_upload_complete(result: JobResult) -> bool:
    if not result.ok:
        return False
    if result.stats.get("partial"):
        return False
    if result.stats.get("web_ok") is not True:
        return False
    return bool(str(result.outputs.get("sheet_id", "") or "").strip())


def _resolve_raid_plan_sheet_id(result: JobResult) -> str:
    union_id = str(result.outputs.get("union_id", "") or "").strip()
    if not union_id:
        return ""
    try:
        sheet_id, _sheet_name = resolve_character_sheet_target(union_id)
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return ""
    return sheet_id


def run_raid_plan_web_app(sheet_id: str) -> JobResult:
    target_sheet_id = str(sheet_id or "").strip()
    if not target_sheet_id:
        return JobResult(ok=False, message="Missing spreadsheet id")
    if not UNION_WEB_APP_URL:
        return JobResult(ok=False, message="Missing UNION_WEB_APP_URL")

    try:
        import requests
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return JobResult(ok=False, message=f"requests import failed: {exc}")

    params = {
        "action": "raid_plan",
        "spreadsheet_id": target_sheet_id,
        "confirm": "1",
    }
    try:
        resp = requests.get(UNION_WEB_APP_URL, params=params, timeout=600)
    except Exception as exc:  # noqa: BLE001
        log_exc(exc)
        return JobResult(ok=False, message=str(exc), outputs={"sheet_id": target_sheet_id})

    body_text = (resp.text or "").strip()
    outputs = {
        "sheet_id": target_sheet_id,
        "web_app_response": body_text[:500],
    }
    if 200 <= resp.status_code < 300:
        lower_body = body_text.lower()
        if lower_body in {"unauthorized", "bad_request", "busy"} or lower_body.startswith("error:"):
            return JobResult(ok=False, message=body_text[:300] or "Raid plan WebApp failed", outputs=outputs)
        return JobResult(ok=True, message=body_text[:300] or "raid plan ok", outputs=outputs)

    return JobResult(
        ok=False,
        message=f"HTTP {resp.status_code} {body_text[:300]}",
        outputs=outputs,
    )


@contextmanager
def _raid_timing(account_index: int, phase: str):
    if os.getenv("BLABLALINK_RAID_TIMINGS") != "1":
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        # Deliberately omit account IDs, session data, payloads and endpoints.
        print(f"raid timing account_index={account_index} phase={phase} elapsed_s={perf_counter() - started:.3f}",
              file=sys.stderr, flush=True)


def run_union_raid_pipeline(
    mode: str = "download",
    scope: str = "single",
    account: str | None = None,
    month: str | None = None,
    season_id: str | None = None,
) -> JobResult:
    # The GUI already uses these scopes. The CLI can likewise keep Chromium
    # and the Sheets transport warm without sharing authenticated Playwright
    # contexts, worksheet snapshots or moving any writes between accounts.
    with reuse_raid_browser(), reuse_gspread_client_for_operation():
        return _run_union_raid_pipeline(mode, scope, account, month, season_id)


def _run_union_raid_pipeline(
    mode: str = "download",
    scope: str = "single",
    account: str | None = None,
    month: str | None = None,
    season_id: str | None = None,
) -> JobResult:
    mode_text = str(mode or "download").strip().lower() or "download"
    if mode_text not in {"download", "full"}:
        return JobResult(ok=False, message=f"Unsupported mode: {mode}")

    scope_text = str(scope or "single").strip().lower() or "single"
    if scope_text not in {"single", "all"}:
        return JobResult(ok=False, message=f"Unsupported scope: {scope}")

    accounts = _resolve_accounts(scope_text, account)
    if not accounts:
        if scope_text == "all":
            return JobResult(ok=False, message="No accounts found in BLABLALINK_UNION_ACCOUNT_MAP_JSON")
        return JobResult(ok=False, message="Missing account")

    requested_month = str(month or "").strip()
    requested_season_id = str(season_id or "").strip()
    results: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    union_summaries: List[Dict[str, Any]] = []
    ok_count = 0

    for account_index, slug in enumerate(accounts, start=1):
        meta = _resolve_account_union_meta(slug)
        entry: Dict[str, Any] = {
            "account": slug,
            "mode": mode_text,
            "season_id": requested_season_id,
            "union_id": meta.get("union_id", ""),
            "sheet_name": meta.get("sheet_name", ""),
            "ok": False,
        }

        with _raid_timing(account_index, "download"):
            download_result = run_union_raid_download(account=slug, season_id=requested_season_id or None)
        entry["download"] = _serialize_result(download_result)
        entry["message"] = download_result.message
        if not entry["union_id"]:
            entry["union_id"] = str(download_result.outputs.get("union_id", "") or "").strip()

        if not download_result.ok:
            failures.append(
                _failure_entry(
                    slug,
                    "download",
                    download_result.message,
                    union_id=str(entry.get("union_id", "") or ""),
                    sheet_name=str(entry.get("sheet_name", "") or ""),
                )
            )
            results.append(entry)
            continue

        if mode_text == "download":
            entry["ok"] = True
            ok_count += 1
            union_summaries.append(
                {
                    "account": slug,
                    "union_id": str(entry.get("union_id", "") or ""),
                    "sheet_name": str(entry.get("sheet_name", "") or ""),
                    "message": "下載成功",
                }
            )
            results.append(entry)
            continue

        data_path = str(download_result.outputs.get("data_path", "")).strip() or None
        month_value = requested_month
        if not month_value:
            try:
                with _raid_timing(account_index, "resolve_month"):
                    month_value = resolve_latest_union_upload_month(data_path=data_path)
            except Exception as exc:  # noqa: BLE001
                entry["message"] = str(exc)
                entry["resolved_month"] = ""
                failures.append(
                    _failure_entry(
                        slug,
                        "resolve_month",
                        str(exc),
                        union_id=str(entry.get("union_id", "") or ""),
                        sheet_name=str(entry.get("sheet_name", "") or ""),
                    )
                )
                results.append(entry)
                continue

        with _raid_timing(account_index, "upload"):
            upload_result = run_union_raid_upload(
                account=slug,
                month=month_value,
                data_path=data_path,
            )
        entry["resolved_month"] = month_value
        entry["upload"] = _serialize_result(upload_result)
        entry["message"] = upload_result.message
        entry["ok"] = upload_result.ok
        if not entry["union_id"]:
            entry["union_id"] = str(upload_result.outputs.get("union_id", "") or "").strip()

        if upload_result.ok and _is_union_upload_complete(upload_result):
            plan_sheet_id = _resolve_raid_plan_sheet_id(upload_result)
            receipt = upload_result.outputs.get("raid_plan_receipt")
            receipt_message = receipt.get("result") if isinstance(receipt, dict) else None
            if (
                plan_sheet_id
                and isinstance(receipt, dict)
                and receipt.get("sheet_id") == plan_sheet_id
                and receipt.get("month") == month_value
                and isinstance(receipt_message, str)
                and re.fullmatch(r"ok: wrote [1-9][0-9]* raid plan rows", receipt_message)
            ):
                # Preserve the previous GET success shape, but do not rewrite
                # an already completed plan for this exact destination.
                plan_result = JobResult(
                    ok=True,
                    message=receipt_message,
                    outputs={"sheet_id": plan_sheet_id, "web_app_response": receipt_message},
                )
                if os.getenv("BLABLALINK_RAID_TIMINGS") == "1":
                    print(f"raid timing account_index={account_index} phase=plan_reused elapsed_s=0.000",
                          file=sys.stderr, flush=True)
            else:
                with _raid_timing(account_index, "plan"):
                    plan_result = run_raid_plan_web_app(plan_sheet_id)
            entry["raid_plan"] = _serialize_result(plan_result)
            if plan_result.ok:
                entry["message"] = f"{upload_result.message}; 排刀完成: {plan_result.message}"
                entry["ok"] = True
            else:
                entry["message"] = f"{upload_result.message}; 排刀失敗: {plan_result.message}"
                entry["ok"] = False
        elif upload_result.ok:
            entry["message"] = f"{upload_result.message}; 未執行排刀: 上傳或 WebApp 同步尚未完整成功"
            entry["ok"] = False

        if entry["ok"]:
            ok_count += 1
            union_summaries.append(
                {
                    "account": slug,
                    "union_id": str(entry.get("union_id", "") or ""),
                    "sheet_name": str(entry.get("sheet_name", "") or ""),
                    "message": "上傳成功 / 排刀完成",
                }
            )
        else:
            failures.append(
                _failure_entry(
                    slug,
                    "upload" if not upload_result.ok else "raid_plan",
                    str(entry.get("message", "") or ""),
                    union_id=str(entry.get("union_id", "") or ""),
                    sheet_name=str(entry.get("sheet_name", "") or ""),
                )
            )

        results.append(entry)

    failed_count = len(results) - ok_count
    summary = {
        "mode": mode_text,
        "scope": scope_text,
        "season_id": requested_season_id,
        "total": len(results),
        "ok_count": ok_count,
        "failed_count": failed_count,
    }
    message = _build_pipeline_message(ok_count, len(results), union_summaries, failures)

    return JobResult(
        ok=failed_count == 0,
        message=message,
        stats=summary,
        outputs={"_summary_only": True, "unions": union_summaries, "failures": failures, "results": results},
    )
