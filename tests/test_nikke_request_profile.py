
import asyncio
from dataclasses import dataclass

from lib.jobs import nikke_parallel_read as parallel


@dataclass
class Reply:
    status: int = 200

    @property
    def headers(self):
        return {}

    async def json(self):
        return {"code": 1301002}


class Gate:
    async def acquire(self):
        pass

    def observe(self, status, code, retry_after):
        self.observation = (status, code, retry_after)


def test_request_profile_preserves_original_result_and_omits_private_fields(monkeypatch):
    class Request:
        async def post(self, url, **kwargs):
            return reply

    reply, gate, observed, profile = Reply(), Gate(), {}, {}
    clock = iter([10, 10.25, 10.75])
    monkeypatch.setattr(parallel.time, "perf_counter", lambda: next(clock))
    wrapper = parallel._ObservedRequests(Request(), gate, observed, profile)
    returned = asyncio.run(wrapper.post(
        "https://host.invalid/GetUserCharacters", data={"intl_open_id": "private-member"}))
    assert returned is reply
    assert gate.observation == (200, "1301002", "")
    assert observed["private-member"] == (200, "1301002", "GetUserCharacters")
    assert profile == {"characters": [1, .25, .5]}

    messages = []
    monkeypatch.setattr(parallel, "log_msg", messages.append)
    result = parallel.JobResult(ok=True, message="", outputs={"_request_profile": profile})
    parallel._report_request_profile(result, 2, "parallel")
    assert result.outputs == {}
    assert messages == ["nikke_request stage=parallel account_index=2 endpoint=characters count=1 gate_s=0.250 network_s=0.500"]

