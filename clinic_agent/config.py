"""Clinic configuration. One YAML file per clinic in clinics/.

Bringing a clinic on means writing its file and running
`clinic-agent check clinics/<name>.yaml`; no code changes. The file says when
the clinic is open, which system holds its schedule, what kinds of visit can be
booked by phone, and who picks up for each kind of handoff.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

Reason = Literal[
    "emergency_symptoms",
    "urgent_symptoms",
    "clinical_question",
    "caller_asked",
    "upset_caller",
    "billing_or_records",
    "new_patient",
    "identity_problem",
    "scheduling_problem",
    "cannot_help",
]
REASONS: tuple[str, ...] = Reason.__args__

REASON_LABELS = {
    "emergency_symptoms": "Possible emergency",
    "urgent_symptoms": "Urgent symptoms",
    "clinical_question": "Clinical question",
    "caller_asked": "Caller asked for a person",
    "upset_caller": "Upset caller",
    "billing_or_records": "Billing or records",
    "new_patient": "New patient",
    "identity_problem": "Could not verify the caller",
    "scheduling_problem": "Scheduling could not be finished",
    "cannot_help": "Outside what the phone agent does",
}

Urgency = Literal["emergency", "urgent", "routine"]


def urgency_of(reason: str) -> Urgency:
    if reason == "emergency_symptoms":
        return "emergency"
    if reason == "urgent_symptoms":
        return "urgent"
    return "routine"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Hours(Strict):
    opens: time
    closes: time

    @model_validator(mode="after")
    def _order(self) -> Hours:
        if self.opens >= self.closes:
            raise ValueError("opens must be before closes")
        return self


class VisitType(Strict):
    id: str = Field(pattern=r"^[a-z_]+$")
    label: str
    minutes: int = Field(gt=0, le=240)


class StaffLine(Strict):
    """A group of people who can pick up, rung in order."""

    label: str
    numbers: list[str] = Field(min_length=1)

    @field_validator("numbers")
    @classmethod
    def _e164(cls, numbers: list[str]) -> list[str]:
        for n in numbers:
            if not re.fullmatch(r"\+[1-9]\d{7,14}", n):
                raise ValueError(f"{n!r} is not an E.164 phone number")
        return numbers


class Route(Strict):
    """Which staff lines to try, in order, when the clinic is open and when it is closed."""

    open: list[str] = Field(min_length=1)
    closed: list[str] = Field(default_factory=list)


class CallbackPromise(Strict):
    urgent_minutes: int = 30
    routine: str = "by the end of the next working day"


class EmrConfig(Strict):
    kind: Literal["fhir", "portal"]
    url: str
    # Names of environment variables, never the values.
    username_env: str | None = None
    password_env: str | None = None
    token_env: str | None = None
    timeout_seconds: float = Field(default=8.0, gt=0, le=30)

    def secret(self, name: str | None) -> str | None:
        return os.environ.get(name) if name else None


class Clinic(Strict):
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    name: str
    phone: str
    timezone: str
    greeting: str
    hours: dict[str, Hours | None]
    visit_types: list[VisitType] = Field(min_length=1)
    emr: EmrConfig
    staff: dict[str, StaffLine]
    routes: dict[Reason, Route]
    ring_seconds: int = Field(default=20, ge=5, le=60)
    callback: CallbackPromise = Field(default_factory=CallbackPromise)
    facts: dict[str, str] = Field(default_factory=dict, description="What the agent may tell anyone who asks.")

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @model_validator(mode="after")
    def _complete(self) -> Clinic:
        missing = [r for r in REASONS if r not in self.routes]
        if missing:
            raise ValueError(f"no route for: {', '.join(missing)}")
        for reason, route in self.routes.items():
            for key in [*route.open, *route.closed]:
                if key not in self.staff:
                    raise ValueError(f"route {reason} names an unknown staff line {key!r}")
        for reason in ("emergency_symptoms", "urgent_symptoms"):
            if not self.routes[reason].closed:
                raise ValueError(f"{reason} needs someone to ring when the clinic is closed")
        if set(self.hours) != set(DAYS):
            raise ValueError("hours must list every day, mon to sun (null for closed)")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def is_open(self, at: datetime) -> bool:
        local = at.astimezone(self.tz)
        hours = self.hours[DAYS[local.weekday()]]
        return bool(hours and hours.opens <= local.time() < hours.closes)

    def lines_for(self, reason: str, at: datetime) -> list[StaffLine]:
        route = self.routes[reason]  # type: ignore[index]
        keys = route.open if self.is_open(at) else route.closed
        return [self.staff[k] for k in keys]

    def visit_type(self, visit_id: str) -> VisitType | None:
        return next((v for v in self.visit_types if v.id == visit_id), None)


def load_clinic(path: str | Path) -> Clinic:
    """Read a clinic file. ${VAR} and ${VAR:-default} are filled from the environment."""
    text = Path(path).read_text()

    def fill(m: re.Match[str]) -> str:
        name, _, default = m.group(1).partition(":-")
        return os.environ.get(name) or default  # an empty value counts as not set, as in a shell

    return Clinic.model_validate(yaml.safe_load(re.sub(r"\$\{([^}]+)\}", fill, text)))
