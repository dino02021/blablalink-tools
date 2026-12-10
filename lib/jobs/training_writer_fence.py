"""Opt-in training writer boundary; transport and publication are separate."""
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4


@dataclass(frozen=True)
class TrainingWriterGrant:
    spreadsheet_id: str
    alliance_id: str
    operation_id: str
    revision: int
    ticket: str | None = None
    terminal: dict | None = None


class TrainingWriterCoordinator(Protocol):
    def begin_training(
        self, *, spreadsheet_id: str, alliance_id: str, operation_id: str,
    ) -> TrainingWriterGrant | None:
        """Fence previous reads and admit one writer for this scope atomically."""

    def record_legacy_ready(self, grant: TrainingWriterGrant) -> bool:
        """Accept an exact current grant; never publish a shadow generation."""


def acquire_training_grant(
    coordinator: TrainingWriterCoordinator, *, spreadsheet_id: str, alliance_id: str,
) -> TrainingWriterGrant:
    if not spreadsheet_id or not alliance_id:
        raise RuntimeError("Training write has no verified destination")
    operation_id = uuid4().hex
    grant = coordinator.begin_training(
        spreadsheet_id=spreadsheet_id, alliance_id=alliance_id, operation_id=operation_id,
    )
    if (
        not isinstance(grant, TrainingWriterGrant)
        or grant.spreadsheet_id != spreadsheet_id
        or grant.alliance_id != alliance_id
        or grant.operation_id != operation_id
        or type(grant.revision) is not int
        or grant.revision < 1
    ):
        raise RuntimeError("Training write admission could not be verified")
    return grant
