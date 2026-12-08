"""Synthetic checks for the fixed-origin diagnostic transport."""
import asyncio
from collections import Counter

import pytest

from lib.jobs import nikke_transport_probe as probe


def test_cookie_metadata_comes_from_chromium_only():
    row = {"name": "synthetic", "value": "example", "domain": "api.example.test",
           "path": "/api", "secure": True, "httpOnly": True}
    exact, domain = list(probe.to_cookiejar([
        row, {**row, "domain": ".example.test", "name": "other", "expires": 1010},
    ]))
    assert exact.discard and exact.expires is None and not exact.domain_specified
    assert exact.secure and exact.path == "/api" and exact.has_nonstandard_attr("HttpOnly")
    assert domain.domain_initial_dot and domain.domain_specified and domain.expires == 1010


def test_request_does_not_contact_any_other_host_or_api():
    class FakeClient:
        async def post(self, *_args, **_kwargs):
            raise AssertionError("Must not send")

    async def check():
        request = probe._RequestClient(FakeClient(), Counter())
        with pytest.raises(ValueError, match="fixed upstream"):
            await request.post("https://example.test/not-approved", data={"only": "synthetic"})
    asyncio.run(check())
