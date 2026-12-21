"""What the agent needs from a clinic's scheduling system, whatever that system is.

Two implementations: fhir.py talks to a FHIR R4 server, portal.py drives a
clinic's web portal with a browser because it has no API. tests/test_emr_contract.py
runs the same tests against both.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol


@dataclass(frozen=True)
class Patient:
    id: str
    first_name: str
    last_name: str
    birth_date: date


@dataclass(frozen=True)
class Opening:
    id: str
    start: datetime
    end: datetime
    clinician: str
    visit_type: str


@dataclass(frozen=True)
class Appointment:
    id: str
    patient_id: str
    start: datetime
    clinician: str
    visit_type: str
    status: str = "booked"


class EmrError(Exception):
    """Base class. The agent never tells a caller something is booked after one of these."""


class EmrUnavailable(EmrError):
    """Down, too slow, or refusing to let us in."""


class OpeningTaken(EmrError):
    """Someone else got the slot between offering it and booking it."""


class NotFound(EmrError):
    """No such appointment or opening."""


class WriteNotConfirmed(EmrError):
    """We sent a change and could not read it back. It may or may not have happened,
    so a person has to look; retrying could book twice."""


class Emr(Protocol):
    name: str

    async def find_patient(self, first_name: str, last_name: str, birth_date: date) -> Patient | None: ...

    async def openings(self, visit_type: str, start: datetime, end: datetime) -> list[Opening]: ...

    async def appointments(self, patient_id: str, after: datetime) -> list[Appointment]: ...

    async def book(self, patient_id: str, opening: Opening, note: str) -> Appointment: ...

    async def reschedule(self, appointment: Appointment, opening: Opening) -> Appointment: ...

    async def cancel(self, appointment: Appointment, reason: str) -> Appointment: ...

    async def aclose(self) -> None: ...
