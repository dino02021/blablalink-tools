"""Capture an already downloaded Moon cohort without changing the Sheets path."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Callable


@dataclass(frozen=True)
class MoonShadowTarget:
    union_id: str
    spreadsheet_id: str
    batch_id: str
    # Bound, deadline-limited outbox client. This callback must not write to
    # Sheets, send notifications, or start another BlaBlaLink collection.
    enqueue: Callable[[dict], bool]
    grant_id: str | None = None


def capture_member(path: Path, player: str, owned, level, observed_at: int):
    """Snapshot the native document and roster level, never Sheets display values."""
    try:
        if type(level) is str and re.fullmatch(r"[1-9][0-9]{0,15}", level):
            level = int(level)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", player) or type(level) is not int or not 0 < level < 2**53:
            return None
        if path.is_symlink():
            return None
        with path.open("rb") as file:
            data = file.read(180_001)
        if len(data) > 180_000:
            return None
        document = json.loads(data)
        if (document.get("member_id") != player or
                document.get("expected_name_codes") != sorted(owned) or
                not isinstance(document.get("healthcheck_context"), dict) or
                not isinstance(document.get("character_details"), list)):
            return None
        return {
            "player": player, "synchroLevel": level, "observedAt": observed_at,
            "expectedOwnedCodes": sorted(owned),
            "document": {k: document[k] for k in (
                "member_id", "expected_name_codes", "healthcheck_context", "character_details",
            )},
        }
    except (OSError, TypeError, ValueError, AttributeError):
        return None


def enqueue_moon_shadow(target, union_id, sheet_id, download, upload, rows, *, prewrite=False):
    """No exception or outbox response can retroactively fail a legacy upload."""
    if target is None or union_id != target.union_id or sheet_id != target.spreadsheet_id:
        return "not_applicable"
    if (not download.ok or download.stats.get("ok_count") != 32 or download.stats.get("total_count") != 32
            or (not prewrite and (not upload.ok or upload.stats.get("ok_count") != 32
                or upload.stats.get("total_count") != 32 or upload.outputs.get("sheet_id") != sheet_id))
            or (prewrite and not target.grant_id)
            or any(job.stats.get(k, 0) != 0 for job in ((download,) if prewrite else (download, upload))
                   for k in ("failed_count", "skipped_count"))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target.batch_id or "")
            or not isinstance(rows, list) or len(rows) != 32
            or any(not isinstance(r, dict) or not isinstance(r.get("player"), str) for r in rows)
            or len({r["player"] for r in rows}) != 32
            or {r["player"] for r in rows} != {m.get("member_id") for m in (download.outputs.get("expected_members") or []) if isinstance(m, dict)}):
        return "held"
    try:
        return "queued" if target.enqueue({
            "scope": "moon", "unionId": union_id, "spreadsheetId": sheet_id,
            "batchId": target.batch_id, "members": sorted(rows, key=lambda r: r["player"]),
        }) is True else "retry"
    except Exception:
        return "retry"
