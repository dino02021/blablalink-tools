"""Opt-in direct D1 transport for the post-Sheets validation snapshot."""
import json
import re
from urllib.request import ProxyHandler, Request, build_opener

from .moon_shadow_capture import MoonShadowTarget

_HOST = "https://api.cloudflare.com"
_ID = r"[1-9][0-9]{0,19}"
_KEY = r"[1-9][0-9]{0,14}"
_ACCOUNT = r"[a-f0-9]{32}"
_DATABASE = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
_LIMIT = 8 * 1024 * 1024

_READ = """SELECT row_number, batch_id, payload FROM healthcheck_shadow_latest
           ORDER BY row_number"""
_EMPTY = "SELECT 1 AS occupied FROM healthcheck_shadow_latest LIMIT 1"
_WRITE = """WITH candidate(row_number, run_number, attempt_number, batch_id, payload) AS (VALUES """
_WRITE += ", ".join(f"({i},?1,?2,?3,?{i + 3})" for i in range(1, 33))
_WRITE += """) INSERT INTO healthcheck_shadow_latest
(row_number, run_number, attempt_number, batch_id, payload)
SELECT row_number, run_number, attempt_number, batch_id, payload FROM candidate
WHERE NOT EXISTS (SELECT 1 FROM healthcheck_shadow_latest)"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _query(path, token, sql, params):
    from .moon_shadow_transport import _NoRedirect
    body = _json({"sql": sql, "params": params}).encode()
    if len(body) > _LIMIT:
        raise ValueError("D1 snapshot exceeds the request budget")
    req = Request(_HOST + path, method="POST", data=body, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json", "Accept": "application/json",
    })
    with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=12) as res:
        if res.status != 200 or res.headers.get_content_type() != "application/json":
            raise ValueError("D1 returned an unexpected response")
        raw = res.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("D1 response exceeds the verification budget")
    doc = json.loads(raw)
    results = doc.get("result")
    if (doc.get("success") is not True or not isinstance(results, list) or
            len(results) != 1 or results[0].get("success") is not True):
        raise ValueError("D1 did not confirm the statement")
    return results[0].get("results", [])


def direct_target(env, *, query=None):
    account = env.get("BLABLALINK_MOON_D1_ACCOUNT_ID", "")
    database = env.get("BLABLALINK_MOON_D1_DATABASE_ID", "")
    token = env.get("BLABLALINK_MOON_D1_API_TOKEN", "")
    union = env.get("BLABLALINK_MOON_SHADOW_UNION_ID", "")
    book = env.get("BLABLALINK_MOON_SHADOW_SHEET_ID", "")
    run, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
    if not all(re.fullmatch(pattern, value) for pattern, value in (
        (_ACCOUNT, account), (_DATABASE, database), (r"[A-Za-z0-9_-]{20,256}", token),
        (_ID, union), (r"[A-Za-z0-9_-]{10,128}", book), (_KEY, run), (_KEY, attempt),
    )):
        print("[nikke] Moon D1 direct: inactive configuration")
        return None
    route = {"scope": "moon", "unionId": union, "spreadsheetId": book,
             "batchId": f"gha_{run}_{attempt}"}
    path = f"/client/v4/accounts/{account}/d1/database/{database}/query"
    send = query or _query

    def ready():
        try:
            return send(path, token, _EMPTY, []) == []
        except Exception:
            return False

    def enqueue(payload):
        if any(payload.get(k) != v for k, v in route.items()):
            return False
        members = payload.get("members")
        if (not isinstance(members, list) or len(members) != 32 or
                any(not isinstance(m, dict) or not isinstance(m.get("player"), str) or
                    not re.fullmatch(_ID, m["player"]) for m in members) or
                len({m["player"] for m in members}) != 32):
            return False
        values = [_json({**route, "member": m}) for m in sorted(members, key=lambda m: m["player"])]
        if any(len(item.encode()) > 200_000 for item in values):
            return False
        send(path, token, _WRITE, [run, attempt, route["batchId"], *values])
        rows = send(path, token, _READ, [])
        return rows == [
            {"row_number": i, "batch_id": route["batchId"], "payload": raw}
            for i, raw in enumerate(values, 1)
        ]

    return MoonShadowTarget(union, book, route["batchId"], enqueue, ready)
