"""Optional, scope-pinned admission for the existing Python training writer."""
import os
import time
import re

from .moon_shadow_transport import _ID, _ORIGIN, _post_json
from .training_writer_fence import TrainingWriterGrant

_BOOK = r"[A-Za-z0-9_-]{10,128}"
_TICKET = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
_PATH = "/v1/training/sheet-writer"
_APPS = r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]{20,180}/exec"


def configured_training_writer(*, workbook, alliance, environ=None, post=None, capture=None):
    """Off means legacy behavior; a configured managed target cannot fall back."""
    env = os.environ if environ is None else environ
    if env.get("BLABLALINK_TRAINING_SHEET_WRITER_ENABLED") != "1":
        return None
    pinned_book = env.get("BLABLALINK_MOON_SHADOW_SHEET_ID", "")
    pinned_alliance = env.get("BLABLALINK_MOON_SHADOW_UNION_ID", "")
    if not re.fullmatch(_BOOK, pinned_book) or not re.fullmatch(_ID, pinned_alliance):
        raise RuntimeError("Managed training destination is not configured")
    if workbook != pinned_book and alliance != pinned_alliance:
        return None
    if (workbook, alliance) != (pinned_book, pinned_alliance):
        raise RuntimeError("Managed training destination does not match the pinned route")
    origin = env.get("BLABLALINK_MOON_SHADOW_ORIGIN", "")
    client = env.get("BLABLALINK_MOON_ACCESS_CLIENT_ID", "")
    secret = env.get("BLABLALINK_MOON_ACCESS_CLIENT_SECRET", "")
    if (not re.fullmatch(_ORIGIN, origin) or origin.endswith((".workers.dev", ".pages.dev"))
            or not re.fullmatch(r"[A-Za-z0-9_.@-]{16,256}", client)
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret)):
        raise RuntimeError("Managed training writer credentials are not configured")
    headers = {"CF-Access-Client-Id": client, "CF-Access-Client-Secret": secret}
    send = post or _post_json

    def request(action, operation, **receipt):
        try:
            return send(origin, _PATH, {"action": action, "spreadsheetId": workbook,
                        "allianceId": alliance, "operation": operation, **receipt}, headers)
        except Exception:
            return None

    class Writer:
        def begin_training(self, *, spreadsheet_id, alliance_id, operation_id):
            if (spreadsheet_id, alliance_id) != (workbook, alliance):
                return None
            reply = request("begin", operation_id, **({"capture": capture} if capture is not None else {}))
            if (not isinstance(reply, dict) or set(reply) != {"status", "operation", "epoch", "ticket", "terminal"}
                    or reply["status"] != "granted" or reply["operation"] != operation_id
                    or type(reply["epoch"]) is not int or reply["epoch"] < 1
                    or not isinstance(reply["ticket"], str) or not re.fullmatch(_TICKET, reply["ticket"])):
                return None
            terminal = reply["terminal"]
            if not isinstance(terminal, dict) or set(terminal) != {"url", "marker", "authorization"}:
                return None
            u, loc, g = terminal["url"], terminal["marker"], terminal["authorization"]
            if (not isinstance(u, str) or not re.fullmatch(_APPS, u)
                    or not isinstance(loc, list) or len(loc) != 3 or any(type(v) is not int for v in loc)
                    or loc[0] < 0 or min(loc[1:]) < 1 or not isinstance(g, dict)
                    or set(g) != {"epoch", "operation", "ticket", "expiresAt", "mac"}
                    or (g["epoch"], g["operation"], g["ticket"]) != (reply["epoch"], operation_id, reply["ticket"])
                    or type(g["expiresAt"]) is not int or not 0 < g["expiresAt"] - time.time_ns() // 1_000_000 <= 305_000
                    or not isinstance(g["mac"], str) or not re.fullmatch("[a-f0-9]{64}", g["mac"])):
                return None
            return TrainingWriterGrant(workbook, alliance, operation_id, reply["epoch"], reply["ticket"], terminal)

        def record_legacy_ready(self, grant):
            if ((grant.spreadsheet_id, grant.alliance_id) != (workbook, alliance) or not grant.ticket):
                return False
            reply = request("finish", grant.operation_id, epoch=grant.revision, ticket=grant.ticket)
            return reply == {"status": "complete", "operation": grant.operation_id}

    return Writer()
