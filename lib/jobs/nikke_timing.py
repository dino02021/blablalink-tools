"""Optional timing records for the training Action, without private identifiers."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from time import perf_counter

from ..log import log_msg


_phase_sink = ContextVar("nikke_phase_sink", default=None)


@contextmanager
def capture_nikke_phases(sink):
    """Capture elapsed phase seconds without printing in an isolated worker."""
    token = _phase_sink.set(sink)
    try:
        yield
    finally:
        _phase_sink.reset(token)


@contextmanager
def nikke_phase(stage: str, account_index: int | None = None):
    if os.getenv("BLABLALINK_NIKKE_PHASE_LOG") != "1":
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        seconds = perf_counter() - start
        sink = _phase_sink.get()
        if sink is not None:
            sink[stage] = sink.get(stage, 0.0) + seconds
        else:
            account_tag = f" account_index={account_index}" if account_index is not None else ""
            log_msg(f"nikke_timing stage={stage}{account_tag} seconds={seconds:.3f}")
