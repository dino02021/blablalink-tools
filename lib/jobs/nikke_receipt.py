"""A closed, aggregate-only completion proof for an opt-in single-member run."""

import re

ALREADY_UPDATED = "already_updated"
REBUILD_NEEDED = "rebuild_needed"
REPORT_STATES = frozenset({ALREADY_UPDATED, REBUILD_NEEDED})


def read_training_report_receipt(status: int, body: str, expected_items: int) -> str:
    """Only accept a completed, exact batch and an explicit report disposition."""
    message = str(body or "").split()
    if not 200 <= status < 300 or not message or message[0] != "ok" or expected_items < 1:
        raise RuntimeError("The training update did not return a complete receipt")
    required = {"route", "items", "processed", "failed", "scoreErrors", "report_status"}
    fields = {}
    for token in message[1:]:
        key, sep, value = token.partition("=")
        if key not in required:
            continue
        if not sep or key in fields:
            raise RuntimeError("The training update returned an ambiguous receipt")
        fields[key] = value
    if (
        fields.keys() != required
        or fields["route"] != "training"
        or any(not re.fullmatch(r"[0-9]{1,8}", fields[key]) for key in ("items", "processed", "failed", "scoreErrors"))
        or any(int(fields[key]) != expected_items for key in ("items", "processed"))
        or any(int(fields[key]) != 0 for key in ("failed", "scoreErrors"))
        or fields["report_status"] not in {"updated", "skipped"}
    ):
        raise RuntimeError("Training or healthcheck completion could not be verified")
    return ALREADY_UPDATED if fields["report_status"] == "updated" else REBUILD_NEEDED
