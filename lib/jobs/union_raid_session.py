"""Reuse Chromium during a raid GUI run, never its logged-in contexts."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from ..log import log_exc


class _RaidBrowser:
    def __init__(self):
        self.loop = None
        self.playwright = None
        self.browser = None

    async def _run(self, state, handler):
        from playwright.async_api import async_playwright

        if self.playwright is None:
            self.playwright = await async_playwright().start()
        if self.browser is None or not self.browser.is_connected():
            self.browser = await self.playwright.chromium.launch(headless=True)
        # Preserve individual session load and the fresh browser context of
        # each old stage. Cookies set by one stage must not leak to the next.
        context = await self.browser.new_context(storage_state=state)
        try:
            return await handler(context)
        finally:
            await context.close()

    def run(self, state, handler):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
        return self.loop.run_until_complete(self._run(state, handler))

    async def _close(self):
        try:
            if self.browser is not None and self.browser.is_connected():
                await self.browser.close()
        finally:
            if self.playwright is not None:
                await self.playwright.stop()

    def close(self):
        if self.loop is None:
            return
        try:
            if self.playwright is not None:
                self.loop.run_until_complete(self._close())
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
                self.loop.run_until_complete(self.loop.shutdown_default_executor())
            finally:
                self.loop.close()


_active_browser: ContextVar[_RaidBrowser | None] = ContextVar("union_raid_browser", default=None)


@contextmanager
def reuse_raid_browser():
    """Scope a lazy browser to one dedicated GUI worker thread."""
    browser = _RaidBrowser()
    token = _active_browser.set(browser)
    try:
        yield
    finally:
        _active_browser.reset(token)
        try:
            browser.close()
        except Exception as exc:  # cleanup must not change the completed job result
            log_exc(exc)


def run_raid_request(state, handler, *, fallback):
    browser = _active_browser.get()
    if browser is None:
        return fallback()
    return browser.run(state, handler)
