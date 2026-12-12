"""Opt-in private bridge between the existing Moon download and Sheets boundary.

No credentials, network clients, logging or scheduled entry points here.
Provide genuinely authenticated pre/post readers and a create-only private
store on the host. Observing a batch never grants write permission.
"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable

MOON_BOOK="1clWsL5q8ZCVvlf6Sh2KX-gqywniz1ima5w1aDT33TuQ"


def _encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class MoonCommitTarget:
    union_id: str
    batch_id: str
    # Return a provider image and a separately verified formal roster revision.
    # Validate IDs/order/labels with the existing admitted roster.
    before: Callable
    # Compare the exact updateCells request projected onto before with an
    # independent post-image from the same workbook, at confirmed provider ACK.
    after: Callable
    persist: Callable
    require_before_write: bool=False


def first_commit_observer(target, guild, book, download, rows):
    if target is None or guild!=target.union_id or book!=MOON_BOOK:
        return None
    if not (type(target) is MoonCommitTarget and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",target.batch_id or "")
            and download.ok and download.stats.get("ok_count")==32 and download.stats.get("total_count")==32
            and not any(download.stats.get(k,0) for k in ("failed_count","skipped_count"))
            and type(rows) is list and len(rows)==32
            and all(isinstance(r,dict) and re.fullmatch(r"[1-9][0-9]{0,19}",str(r.get("player","")))
                    and type(r.get("observedAt")) is int and r["observedAt"]>0
                    and isinstance(r.get("document"),dict) and r["document"].get("member_id")==r["player"] for r in rows)):
        return None
    cohort=deepcopy(sorted(rows,key=lambda r:r["player"]))
    ids=tuple(r["player"] for r in cohort)
    expected=download.outputs.get("expected_members")
    if (not isinstance(expected,list) or len(expected)!=32 or len(set(ids))!=32
            or set(ids)!={r.get("member_id") for r in expected if isinstance(r,dict)}):
        return None
    used=False
    try:
        before,roster_revision=target.before(book,ids)
        if not (isinstance(before,dict) and before.get("spreadsheetId")==book
                and re.fullmatch(r"[a-f0-9]{64}",roster_revision or "")):
            return None
    except Exception:
        return None

    def observe(book_ack,body,submitted_ms,terminal_ms):
        nonlocal used
        if used:
            return False
        used=True
        if (book_ack!=book or type(submitted_ms) is not int or type(terminal_ms) is not int
                or not all(r["observedAt"]<=submitted_ms<=terminal_ms for r in cohort)
                or not isinstance(body,dict) or set(body)!={"requests"}
                or not isinstance(body["requests"],list) or not body["requests"]):
            return False
        # Callback validates original writer ownership plus the entire
        # provider postimage; a truthy status or a job end time is insufficient.
        evidence=target.after(book,before,body,roster_revision,ids)
        if not (isinstance(evidence,dict) and set(evidence)=={"preimage_sha256","postimage_sha256","request_sha256"}
                and all(re.fullmatch(r"[a-f0-9]{64}",v or "") for v in evidence.values())):
            return False
        bundle={"workbook":book,"guild":guild,"batch":target.batch_id,
                "roster_revision":roster_revision,"submitted_ms":submitted_ms,"acknowledged_ms":terminal_ms,
                "request":body,"source":cohort,"preimage":before,**evidence}
        return target.persist(target.batch_id,bundle) is True
    return observe


def private_create_once(directory):
    """Persist only under an enrolled existing private local directory."""
    root=Path(directory)
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError("untrusted receipt directory")

    def persist(batch,bundle):
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",batch or "")
                or bundle.get("batch")!=batch or bundle.get("workbook")!=MOON_BOOK):
            return False
        receipt=root/("moon-commit-"+sha256(batch.encode()).hexdigest()+".json")
        temp=None
        try:
            with NamedTemporaryFile(dir=root,prefix=".moon-commit-",delete=False) as f:
                temp=Path(f.name)
                f.write(_encode(bundle))
                f.flush()
                os.fsync(f.fileno())
            os.link(temp,receipt)
            return True
        except FileExistsError:
            return False
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    return persist
