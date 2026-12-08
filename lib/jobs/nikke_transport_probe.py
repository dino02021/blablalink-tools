"""Diagnostic-only fixed-origin HTTP/2 experiment; never a production fallback."""
from collections import Counter
from contextlib import asynccontextmanager
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
import os

from ..constants import CHAR_DETAILS_URL, GUILDMEMBERS_URL, UNIONINFO_URL, USER_CHARACTERS_URL

_ALLOWED = {UNIONINFO_URL, GUILDMEMBERS_URL, USER_CHARACTERS_URL, CHAR_DETAILS_URL}


def to_cookiejar(cookies):
    jar = CookieJar(policy=DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))
    for item in cookies:
        domain = item["domain"]
        # Only import cookies already accepted by Chromium for approved URLs.
        # Preserve host-only, domain/path, expiry, and secure attributes.
        expires = item.get("expires", -1)
        expires = None if expires == -1 else int(expires)
        jar.set_cookie(Cookie(
            version=0,
            name=item["name"],
            value=item["value"],
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=domain.startswith("."),
            domain_initial_dot=domain.startswith("."),
            path=item["path"],
            path_specified=True,
            secure=item["secure"],
            expires=expires,
            discard=expires is None,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None} if item.get("httpOnly") else {},
        ))
    return jar


class _Response:
    def __init__(self, inner):
        self.inner = inner
        self.status = inner.status_code
        self.headers = inner.headers

    async def json(self):
        return self.inner.json()

    async def text(self):
        return self.inner.text


class _RequestClient:
    def __init__(self, client, protocols):
        self.client = client
        self.protocols = protocols

    async def post(self, url, *, data):
        if url not in _ALLOWED:
            raise ValueError("Transport probe not permitted outside fixed upstream endpoints")
        result = await self.client.post(url, json=data)
        self.protocols[result.http_version] += 1
        return _Response(result)


@asynccontextmanager
async def diagnostic_request_context(context, report):
    import httpx

    if any(os.environ.get(name) for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                               "http_proxy", "https_proxy", "all_proxy")):
        raise RuntimeError("Transport probe requires an unproxied connection")
    cdp = await context.browser.new_browser_cdp_session()
    try:
        agent = (await cdp.send("Browser.getVersion"))["userAgent"]
    finally:
        await cdp.detach()
    jar = to_cookiejar(await context.cookies(sorted(_ALLOWED)))
    headers = {"User-Agent": agent, "Accept": "*/*", "Accept-Encoding": "gzip,deflate,br"}
    protocols = Counter()
    try:
        async with httpx.AsyncClient(
            http2=True,
            cookies=jar,
            headers=headers,
            timeout=30.0,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            yield _RequestClient(client, protocols)
    finally:
        report.update(protocols)
