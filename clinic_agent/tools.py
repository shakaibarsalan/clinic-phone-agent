"""The tools the model can call, and what they do.

Three rules are enforced here in code, whatever the model does:
- nothing about a patient is read or changed before find_patient has succeeded;
- a change is only saved if the caller heard its day and time, and no other
  time, just before they answered;
- times come from openings this call has offered, never from the model.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import REASONS, Clinic, Reason
from .emr.base import (
    Appointment,
    Emr,
    EmrUnavailable,
    NotFound,
    Opening,
    OpeningTaken,
    Patient,
    WriteNotConfirmed,
)
from .spoken import spoken_time, was_read_out
from .store import Store

log = logging.getLogger(__name__)
SEARCH_DAYS = 14
MAX_LOOKUPS = 3  # failed tries at a name and birth date per call, so nobody can guess their way in


class Args(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class FindPatient(Args):
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    date_of_birth: date = Field(description="YYYY-MM-DD")


class FindOpenings(Args):
    visit_type: str
    from_date: date = Field(description="YYYY-MM-DD")
    to_date: date = Field(description="YYYY-MM-DD")
    part_of_day: Literal["any", "morning", "afternoon"] = "any"
    doctor: str = Field(default="", description="Only if the caller asked for one, such as Dr. Shaw")


class Book(Args):
    opening: str = Field(description="An opening id from find_openings, such as T1")
    about: str = Field(default="", description="What the visit is for, in the caller's words")


class ListAppointments(Args):
    pass


class Move(Args):
    appointment: str = Field(description="An appointment id from list_appointments, such as A1")
    opening: str = Field(description="An opening id from find_openings, such as T1")


class Cancel(Args):
    appointment: str = Field(description="An appointment id from list_appointments, such as A1")
    why: str = Field(default="", description="The caller's reason, if they gave one")


class Transfer(Args):
    reason: Reason
    summary: str = Field(min_length=5, description="For the person picking up: who is calling, what they need, what has been done so far. One or two sentences, only facts from this call.")
    quote: str = Field(default="", description="The caller's exact words that made you decide")


class CallbackDetails(Args):
    phone: str = Field(min_length=7, description="The number to call back")
    best_time: str = Field(default="any time")
    about: str = Field(min_length=3, description="What the callback is about")


class EndCall(Args):
    pass


def _tool(name: str, description: str, args: type[Args]) -> dict[str, Any]:
    schema = args.model_json_schema()
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}


def tool_specs(clinic: Clinic) -> list[dict[str, Any]]:
    specs = [
        _tool("find_patient", "Check who the patient is. Needed before anything about appointments.", FindPatient),
        _tool("find_openings", "Free appointment times for a kind of visit.", FindOpenings),
        _tool("list_appointments", "The patient's upcoming appointments.", ListAppointments),
        _tool("book_appointment", "Book one of the openings you offered, once you have read back its day and time and the caller has said yes.", Book),
        _tool("move_appointment", "Move an existing appointment to one of the openings you offered, once you have read back the new day and time and the caller has said yes.", Move),
        _tool("cancel_appointment", "Cancel an existing appointment, once you have read back its day and time and the caller has said yes.", Cancel),
        _tool("transfer_to_person", "Get a person on the line now. They hear your summary before they are connected.", Transfer),
        _tool("save_callback_details", "After nobody picked up: the number, time and subject for the call back.", CallbackDetails),
        _tool("end_call", "Hang up after you have said goodbye and the caller has nothing else.", EndCall),
    ]
    specs[1]["function"]["parameters"]["properties"]["visit_type"]["enum"] = [v.id for v in clinic.visit_types]
    assert specs[6]["function"]["parameters"]["properties"]["reason"]["enum"] == list(REASONS)
    return specs


@dataclass
class Desk:
    """The scheduling tools for one call, and what this call is allowed to touch."""

    clinic: Clinic
    emr: Emr
    store: Store
    call_id: str
    clock: Callable[[], datetime]
    turn: int = 0
    patient: Patient | None = None
    failed_lookups: int = 0
    openings: dict[str, Opening] = field(default_factory=dict)
    appointments: dict[str, Appointment] = field(default_factory=dict)
    heard: str = ""  # what the agent said just before the caller's latest words
    read_back: dict[tuple[str, ...], int] = field(default_factory=dict)
    waiting: str = ""  # what has been read back but not saved: "booked", "moved" or "cancelled"
    unconfirmed: str = ""  # set when a change may or may not have been saved; a person has to look

    async def run(self, name: str, raw: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, tuple[type[Args], Callable[[Any], Awaitable[dict[str, Any]]]]] = {
            "find_patient": (FindPatient, self.find_patient), "find_openings": (FindOpenings, self.find_openings),
            "list_appointments": (ListAppointments, self.list_appointments), "book_appointment": (Book, self.book),
            "move_appointment": (Move, self.move), "cancel_appointment": (Cancel, self.cancel)}
        if name not in handlers:
            return {"error": f"there is no tool called {name}"}
        model, handler = handlers[name]
        try:
            args = model.model_validate(raw)
        except ValidationError as exc:
            return {"error": "; ".join(f"{e['loc'][0] if e['loc'] else 'input'}: {e['msg']}" for e in exc.errors())}
        try:
            return await handler(args)
        except OpeningTaken:
            self.waiting = ""
            return {"error": "someone else just took that time", "next": "say sorry, call find_openings again and offer other times; no need to transfer"}
        except WriteNotConfirmed:
            self.unconfirmed = name
            log.error("call %s: %s could not be confirmed", self.call_id, name)
            return {"error": "the change was sent but could not be confirmed, so it may or may not be saved",
                    "next": "don't say it is done and don't try again; transfer with reason scheduling_problem"}
        except (EmrUnavailable, NotFound) as exc:
            log.warning("call %s: %s failed: %s", self.call_id, name, type(exc).__name__)
            return {"error": "the scheduling system is not responding", "next": "transfer with reason scheduling_problem"}

    def _said(self, start: datetime) -> str:
        return spoken_time(start.astimezone(self.clinic.tz))

    def _visit(self, visit_id: str) -> str:
        visit = self.clinic.visit_type(visit_id)
        return visit.label if visit else "visit"

    def _not_agreed(self, done: str, what: str, *change: str, to: Opening | Appointment, old: Appointment | None = None) -> dict[str, Any] | None:
        """None if the caller has just heard this change and answered. Otherwise what to read back, with nothing saved."""
        tz = self.clinic.tz
        if self.read_back.get(change, self.turn) < self.turn or was_read_out(
                self.heard, to.start.astimezone(tz), now=self.clock().astimezone(tz),
                others=(old.start.astimezone(tz),) if old else (), doctors=(to.clinician, old.clinician if old else "")):
            return None
        self.read_back[change] = self.turn
        self.waiting = done
        return {"status": f"NOT {done} yet", "read_back": what,
                "next": f"read this back and ask if it is right; after they say yes, call this tool again, and only then is it {done}"}

    def _saved(self, done: str, appointment_id: str, what: str) -> dict[str, Any]:
        self.waiting = ""
        self.store.add_change(self.call_id, done, appointment_id, self.clock())
        return {"status": done, "appointment": what}

    async def find_patient(self, a: FindPatient) -> dict[str, Any]:
        if self.failed_lookups >= MAX_LOOKUPS:
            return {"error": "no more tries on this call", "next": "transfer with reason identity_problem"}
        found = await self.emr.find_patient(a.first_name, a.last_name, a.date_of_birth)
        if not found:
            self.failed_lookups += 1
            nxt = ("transfer with reason identity_problem" if self.failed_lookups >= 2
                   else "don't transfer yet: ask them to say the name and date of birth again, then try once more")
            return {"found": False, "next": nxt}
        if self.patient and self.patient.id != found.id:
            self.appointments.clear()
        self.patient = found
        return {"found": True, "patient": f"{found.first_name} {found.last_name}"}

    async def find_openings(self, a: FindOpenings) -> dict[str, Any]:
        if not self.clinic.visit_type(a.visit_type):
            return {"error": "unknown visit_type"}
        now = self.clock()
        start = max(datetime.combine(a.from_date, time.min, self.clinic.tz), now)
        end = min(datetime.combine(a.to_date, time.max, self.clinic.tz), start + timedelta(days=SEARCH_DAYS))
        rows = await self.emr.openings(a.visit_type, start, end) if end > start else []
        if a.part_of_day != "any":
            rows = [o for o in rows if (o.start.astimezone(self.clinic.tz).hour < 12) == (a.part_of_day == "morning")]
        if a.doctor:
            wanted = a.doctor.split()[-1].lower()
            rows = [o for o in rows if wanted in o.clinician.lower().split()]
        picked: list[Opening] = []
        for o in rows:
            same_day = [p for p in picked if p.start.date() == o.start.date()]
            if len(picked) < 4 and len(same_day) < 2 and all(p.start != o.start for p in picked):
                picked.append(o)
        if not picked:
            return {"openings": [], "next": "say nothing is free then and offer to look at other days" + (" or another doctor" if a.doctor else "")}
        out = []
        for o in picked:
            key = next((k for k, v in self.openings.items() if v == o), None) or f"T{len(self.openings) + 1}"
            self.openings[key] = o
            out.append({"id": key, "when": self._said(o.start), "with": o.clinician})
        return {"openings": out}

    async def list_appointments(self, _: ListAppointments) -> dict[str, Any]:
        if not self.patient:
            return {"error": "check who the patient is first with find_patient"}
        rows = await self.emr.appointments(self.patient.id, self.clock())
        self.appointments = {f"A{i}": a for i, a in enumerate(rows, start=1)}
        return {"appointments": [{"id": k, "when": self._said(a.start), "with": a.clinician, "visit": self._visit(a.visit_type)}
                                 for k, a in self.appointments.items()]}

    async def book(self, a: Book) -> dict[str, Any]:
        opening = self.openings.get(a.opening)
        if not self.patient:
            return {"error": "check who the patient is first with find_patient"}
        if not opening:
            return {"error": "that is not one of the openings you offered; use find_openings"}
        what = f"{self._visit(opening.visit_type)} for {self.patient.first_name} {self.patient.last_name} on {self._said(opening.start)} with {opening.clinician}"
        if ask_first := self._not_agreed("booked", what, self.patient.id, opening.id, to=opening):
            return ask_first
        made = await self.emr.book(self.patient.id, opening, re.sub(r"\s+", " ", a.about))
        return self._saved("booked", made.id, what)

    async def move(self, a: Move) -> dict[str, Any]:
        current, opening = self.appointments.get(a.appointment), self.openings.get(a.opening)
        if not self.patient or not current:
            return {"error": "use list_appointments first and pass one of its ids"}
        if not opening:
            return {"error": "that is not one of the openings you offered; use find_openings"}
        what = f"{self._visit(current.visit_type)} from {self._said(current.start)} to {self._said(opening.start)} with {opening.clinician}"
        if ask_first := self._not_agreed("moved", what, current.id, opening.id, to=opening, old=current):
            return ask_first
        moved = await self.emr.reschedule(current, opening)
        self.appointments[a.appointment] = moved
        return self._saved("moved", moved.id, what)

    async def cancel(self, a: Cancel) -> dict[str, Any]:
        current = self.appointments.get(a.appointment)
        if not self.patient or not current:
            return {"error": "use list_appointments first and pass one of its ids"}
        what = f"{self._visit(current.visit_type)} on {self._said(current.start)} with {current.clinician}"
        if ask_first := self._not_agreed("cancelled", what, current.id, to=current):
            return ask_first
        gone = await self.emr.cancel(current, a.why or "cancelled by phone")
        del self.appointments[a.appointment]
        return self._saved("cancelled", gone.id, what)
