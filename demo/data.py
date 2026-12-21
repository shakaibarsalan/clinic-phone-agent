"""Synthetic patients, clinicians and two weeks of schedule. Nobody here is real.

The same data feeds the FHIR server (as a transaction bundle, so it loads into
any FHIR R4 server) and the demo web portal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

VISIT_SYSTEM = "urn:clinic-phone-agent:visit-type"
ALL_VISITS = ("annual_physical", "follow_up", "sick_visit")
SHORT_VISITS = ("follow_up", "sick_visit")
DAY = (("09:00", ALL_VISITS), ("09:30", ALL_VISITS), ("10:00", ALL_VISITS), ("11:00", ALL_VISITS),
       ("13:30", ALL_VISITS), ("14:30", ALL_VISITS), ("15:30", SHORT_VISITS), ("16:00", SHORT_VISITS))

PATIENTS = [
    ("pat-lopez", "Maria", "Lopez", "1984-03-12"),
    ("pat-okafor", "James", "Okafor", "1961-11-02"),
    ("pat-thompson", "Ava", "Thompson", "1997-07-25"),
    ("pat-kim", "Daniel", "Kim", "1975-01-30"),
    ("pat-noor", "Fatima", "Noor", "1990-09-09"),
    ("pat-hayes", "Robert", "Hayes", "1948-05-17"),
    ("pat-rossi-s", "Sofia", "Rossi", "2019-04-03"),
    ("pat-rossi-e", "Ethan", "Rossi", "2021-10-14"),
    ("pat-miller", "Grace", "Miller", "1969-12-21"),
    ("pat-smith-a", "John", "Smith", "1958-02-14"),
    ("pat-smith-b", "John", "Smith", "1987-06-30"),
]
CLINICIANS = {"shaw": "Dr. Alan Shaw", "raman": "Dr. Priya Raman"}

# patient, clinician, days after the first working day, time, visit type
BOOKED = [
    ("pat-lopez", "shaw", 2, "10:00", "follow_up"),
    ("pat-okafor", "raman", 5, "09:00", "annual_physical"),
    ("pat-miller", "raman", 1, "14:30", "sick_visit"),
    ("pat-rossi-s", "raman", 6, "13:30", "annual_physical"),
    ("pat-hayes", "shaw", 1, "11:00", "follow_up"),
    ("pat-hayes", "raman", 7, "09:30", "annual_physical"),
]
# Slots that are simply not free, so the schedule doesn't look empty.
BLOCKED = [("shaw", 0, "13:30"), ("shaw", 1, "09:00"), ("shaw", 1, "09:30"), ("raman", 0, "14:30"),
           ("raman", 2, "09:00"), ("raman", 2, "09:30"), ("shaw", 3, "09:00"), ("raman", 4, "11:00")]


@dataclass
class SlotRow:
    id: str
    clinician: str
    start: datetime
    end: datetime
    visits: tuple[str, ...]
    free: bool = True


@dataclass
class BookingRow:
    id: str
    patient_id: str
    slot_id: str
    visit_type: str
    status: str = "booked"
    note: str = ""


@dataclass
class DemoData:
    first_day: date
    tz: ZoneInfo
    slots: dict[str, SlotRow] = field(default_factory=dict)
    bookings: dict[str, BookingRow] = field(default_factory=dict)

    def __post_init__(self) -> None:
        days, d = [], self.first_day
        while len(days) < 10:
            if d.weekday() < 5:
                days.append(d)
            d += timedelta(days=1)
        for key in CLINICIANS:
            for day in days:
                for hhmm, visits in DAY:
                    start = datetime.combine(day, time.fromisoformat(hhmm), self.tz)
                    sid = f"slot-{key}-{day:%Y%m%d}-{hhmm.replace(':', '')}"
                    self.slots[sid] = SlotRow(sid, key, start, start + timedelta(minutes=30), visits)
        for i, (patient, key, n, hhmm, visit) in enumerate(BOOKED, start=1):
            sid = f"slot-{key}-{days[n]:%Y%m%d}-{hhmm.replace(':', '')}"
            self.slots[sid].free = False
            self.bookings[f"appt-{i}"] = BookingRow(f"appt-{i}", patient, sid, visit)
        for key, n, hhmm in BLOCKED:
            self.slots[f"slot-{key}-{days[n]:%Y%m%d}-{hhmm.replace(':', '')}"].free = False

    def fhir_bundle(self) -> dict:
        """Everything as one FHIR transaction with client-assigned ids."""
        resources: list[dict] = []
        for pid, first, last, dob in PATIENTS:
            resources.append({"resourceType": "Patient", "id": pid, "active": True, "birthDate": dob,
                              "name": [{"use": "official", "family": last, "given": [first]}]})
        for key, name in CLINICIANS.items():
            resources.append({"resourceType": "Practitioner", "id": f"prac-{key}", "name": [{"text": name}]})
            resources.append({"resourceType": "Schedule", "id": f"sched-{key}", "active": True,
                              "actor": [{"reference": f"Practitioner/prac-{key}", "display": name}]})
        for s in self.slots.values():
            resources.append({
                "resourceType": "Slot", "id": s.id, "status": "free" if s.free else "busy",
                "schedule": {"reference": f"Schedule/sched-{s.clinician}", "display": CLINICIANS[s.clinician]},
                "serviceType": [{"coding": [{"system": VISIT_SYSTEM, "code": v}]} for v in s.visits],
                "start": s.start.isoformat(), "end": s.end.isoformat()})
        for b in self.bookings.values():
            s = self.slots[b.slot_id]
            resources.append({
                "resourceType": "Appointment", "id": b.id, "status": b.status,
                "serviceType": [{"coding": [{"system": VISIT_SYSTEM, "code": b.visit_type}]}],
                "start": s.start.isoformat(), "end": s.end.isoformat(),
                "slot": [{"reference": f"Slot/{s.id}"}],
                "participant": [
                    {"actor": {"reference": f"Patient/{b.patient_id}"}, "status": "accepted"},
                    {"actor": {"reference": f"Practitioner/prac-{s.clinician}", "display": CLINICIANS[s.clinician]},
                     "status": "accepted"}]})
        return {"resourceType": "Bundle", "type": "transaction", "entry": [
            {"resource": r, "request": {"method": "PUT", "url": f"{r['resourceType']}/{r['id']}"}} for r in resources]}
