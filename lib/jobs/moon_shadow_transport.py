"""Opt-in transport from the hosted Nikke runner to an Access-protected Moon ingress."""
import json
import os
import re
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .moon_shadow_capture import MoonShadowTarget

_ORIGIN = r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
_TOKEN = r"[A-Za-z0-9_-]{16,128}"
_ID = r"[1-9][0-9]{0,19}"
_LIMIT = 6 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_json(origin, path, payload, headers):
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > _LIMIT:
        return None
    request = Request(origin + path, method="POST", data=encoded, headers={
        "Content-Type": "application/json; charset=utf-8", "Accept": "application/json", **headers,
    })
    # Never redirect or use proxy settings with service credentials.
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=6) as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            return None
        data = response.read(2049)
        return json.loads(data) if len(data) <= 2048 else None


def moon_shadow_target_from_actions(*, scope, account, member_id, member_sheet_id,
                                   require_member_report_receipt, environ=None, post=None, now=None):
    """Acquire an opaque capture grant before touching BlaBlaLink, once per attempt."""
    env = os.environ if environ is None else environ
    if env.get("BLABLALINK_MOON_D1_ONCE") == "true":
        if (env.get("BLABLALINK_MOON_D1_ONCE_ENABLED") != "1"
                or env.get("GITHUB_ACTIONS") != "true"
                or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
                or env.get("GITHUB_REF") != "refs/heads/main"
                or env.get("GITHUB_REPOSITORY") != "dino02021/blablalink-tools"
                or env.get("GITHUB_WORKFLOW_REF") !=
                   "dino02021/blablalink-tools/.github/workflows/nikke_pipeline_run.yml@refs/heads/main"
                or env.get("GITHUB_ACTOR") != "dino02021"
                or env.get("GITHUB_RUN_ATTEMPT") != "1"
                or any(env.get(k) for k in ("SCHEDULER_SOURCE", "SCHEDULER_JOB_NAME", "SCHEDULER_FIRE_TIME"))
                or env.get("VERIFY_PARALLEL_READ") == "true"
                or scope != "single" or account or member_id or member_sheet_id or require_member_report_receipt):
            return None
        from .moon_shadow_direct import direct_target
        return direct_target(env)
    if (env.get("BLABLALINK_MOON_SHADOW_ENABLED") != "1" or
            env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or
            env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_REPOSITORY") != "dino02021/blablalink-tools" or
            scope != "all" or account or member_id or member_sheet_id or require_member_report_receipt):
        return None
    mode = env.get("BLABLALINK_MOON_SHADOW_TRANSPORT", "")
    if mode not in ("", "access"):
        return None
    try:
        origin = env.get("BLABLALINK_MOON_SHADOW_ORIGIN", "")
        client = env.get("BLABLALINK_MOON_ACCESS_CLIENT_ID", "")
        secret = env.get("BLABLALINK_MOON_ACCESS_CLIENT_SECRET", "")
        union = env.get("BLABLALINK_MOON_SHADOW_UNION_ID", "")
        book = env.get("BLABLALINK_MOON_SHADOW_SHEET_ID", "")
        run, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
        if (not re.fullmatch(_ORIGIN, origin) or origin.endswith((".workers.dev", ".pages.dev")) or
                not re.fullmatch(r"[A-Za-z0-9_.@-]{16,256}", client) or
                not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret) or
                not re.fullmatch(_ID, union) or not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", book) or
                not re.fullmatch(_ID, run) or not re.fullmatch(_ID, attempt)):
            print("[nikke] Moon D1 shadow: inactive configuration")
            return None
        headers = {"CF-Access-Client-Id": client, "CF-Access-Client-Secret": secret}
        clock = now or (lambda: time.time_ns() // 1_000_000)
        send = post or _post_json
        batch = f"gha_{run}_{attempt}"
        route = {"scope": "moon", "batchId": batch, "unionId": union, "spreadsheetId": book}
        grant = send(origin, "/v1/moon/capture-grant", route, headers)
        if (not isinstance(grant, dict) or set(grant) != {"status", "batchId", "grantId", "expiresAt"} or
                grant["status"] != "issued" or grant["batchId"] != batch or
                not re.fullmatch(_TOKEN, grant["grantId"]) or type(grant["expiresAt"]) is not int or
                not 0 < grant["expiresAt"] - clock() <= 900_000):
            print("[nikke] Moon D1 shadow: capture grant unavailable")
            return None
        grant_id, expires_at = grant["grantId"], grant["expiresAt"]

        def enqueue(payload):
            if clock() >= expires_at or not all(payload.get(k) == v for k, v in route.items()):
                return False
            reply = send(origin, "/v1/moon/capture-submit", {"grantId": grant_id, "payload": payload}, headers)
            return (isinstance(reply, dict) and set(reply) == {"status", "count"} and
                    reply["status"] in ("queued", "duplicate", "already_delivered") and
                    type(reply["count"]) is int and reply["count"] == 32)

        return MoonShadowTarget(union, book, batch, enqueue)
    except Exception:
        print("[nikke] Moon D1 shadow: capture grant unavailable")
        return None
