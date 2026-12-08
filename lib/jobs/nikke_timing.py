"""Optional timing records for the training Action, without private identifiers."""
from contextlib import contextmanager
import os
from time import perf_counter

from ..log import log_msg


@contextmanager
def nikke_phase(stage: str, account_index: int | None = None):
    if os.getenv("BLABLALINK_NIKKE_PHASE_LOG") != "1":
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        account_tag = f" account_index={account_index}" if account_index is not None else ""
        log_msg(f"nikke_timing stage={stage}{account_tag} seconds={perf_counter() - start:.3f}")
