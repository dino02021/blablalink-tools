"""Opt-in roster admission. The legacy game response is not completeness proof."""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Protocol
from uuid import uuid4


@dataclass(frozen=True)
class RosterWriterGrant:
    spreadsheet_id: str
    alliance_id: str
    operation_id: str
    revision: int
    roster_digest: str


class RosterWriterCoordinator(Protocol):
    def begin_roster(
        self, *, spreadsheet_id: str, alliance_id: str, operation_id: str,
        roster_digest: str, member_count: int,
    ) -> RosterWriterGrant | None:
        """Attest an independently complete roster and fence this scope atomically."""

    def record_roster_written(self, grant: RosterWriterGrant) -> bool:
        """Record a current Sheets commit; never mark a report ready or publish D1."""


def acquire_roster_grant(
    coordinator: RosterWriterCoordinator, *, spreadsheet_id: str,
    alliance_id: str, member_ids: list[str],
) -> RosterWriterGrant:
    if not spreadsheet_id or not alliance_id or not member_ids:
        raise RuntimeError("Roster write has no verified destination or members")
    digest = sha256(json.dumps(sorted(member_ids), separators=(",", ":")).encode()).hexdigest()
    operation = uuid4().hex
    grant = coordinator.begin_roster(
        spreadsheet_id=spreadsheet_id, alliance_id=alliance_id, operation_id=operation,
        roster_digest=digest, member_count=len(member_ids),
    )
    if (
        not isinstance(grant, RosterWriterGrant)
        or grant.spreadsheet_id != spreadsheet_id
        or grant.alliance_id != alliance_id
        or grant.operation_id != operation
        or grant.roster_digest != digest
        or type(grant.revision) is not int
        or grant.revision < 1
    ):
        raise RuntimeError("Complete roster admission could not be verified")
    return grant
