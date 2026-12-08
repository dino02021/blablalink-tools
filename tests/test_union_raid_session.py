"""The GUI shares an engine, not a login context or failure result."""

from types import SimpleNamespace

import pytest

from lib.jobs.union_raid_session import reuse_raid_browser, run_raid_request


def test_raid_request_without_gui_scope_keeps_existing_execution():
    assert run_raid_request({}, None, fallback=lambda: "original") == "original"


def test_raid_browser_reuses_engine_closes_every_context_and_recovers_after_job_error(monkeypatch):
    import playwright.async_api

    events = []

    class Context:
        def __init__(self, state):
            self.state = state
        async def close(self):
            events.append(("context_close", self.state["account"]))

    class Browser:
        def is_connected(self):
            return True
        async def new_context(self, *, storage_state):
            events.append(("context_new", storage_state["account"]))
            return Context(storage_state)
        async def close(self):
            events.append("browser_close")

    async def launch(*, headless):
        assert headless is True
        events.append("launch")
        return Browser()

    async def stop():
        events.append("stop")

    async def start():
        events.append("start")
        return SimpleNamespace(chromium=SimpleNamespace(launch=launch), stop=stop)

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: SimpleNamespace(start=start))

    async def handler(context):
        if context.state["account"] == "error":
            raise ValueError("fixture")
        return context.state["account"]

    def fallback():
        pytest.fail("GUI ran the original fresh-browser transport")

    with reuse_raid_browser():
        assert run_raid_request({"account": "first"}, handler, fallback=fallback) == "first"
        with pytest.raises(ValueError, match="fixture"):
            run_raid_request({"account": "error"}, handler, fallback=fallback)
        assert run_raid_request({"account": "last"}, handler, fallback=fallback) == "last"

    assert events == [
        "start", "launch", ("context_new", "first"), ("context_close", "first"),
        ("context_new", "error"), ("context_close", "error"),
        ("context_new", "last"), ("context_close", "last"), "browser_close", "stop",
    ]
    assert run_raid_request({}, None, fallback=lambda: "original") == "original"
