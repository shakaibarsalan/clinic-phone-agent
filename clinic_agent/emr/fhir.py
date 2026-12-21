"""Scheduling against a FHIR R4 server.

Booking changes two resources (the Slot becomes busy, an Appointment is
created), so it goes as one transaction, and the Slot update carries ifMatch
with the version we read. If someone else took the slot in between, the server
refuses the whole transaction and nobody is double-booked. Every write is read
back before the agent may tell the caller it is done.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import httpx

from .base import Appointment, EmrUnavailable, NotFound, Opening, OpeningTaken, Patient, WriteNotConfirmed
from .names import pick_patient

VISIT_SYSTEM = "urn:clinic-phone-agent:visit-type"


def _ref_id(reference: str) -> str:
    return reference.split("/")[1]


def _visit(resource: dict[str, Any]) -> str:
    for service in resource.get("serviceType", []):
        for coding in service.get("coding", []):
            if coding.get("system") == VISIT_SYSTEM:
                return coding["code"]
    return ""


class FhirEmr:
    name = "fhir"

    def __init__(self, url: str, *, token: str | None = None, timeout: float = 8.0, http: httpx.AsyncClient | None = None):
        headers = {"Accept": "application/fhir+json", "Content-Type": "application/fhir+json", "Cache-Control": "no-cache"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.url = url.rstrip("/")
        self.http = http or httpx.AsyncClient()
        self.headers = headers
        self.timeout = timeout

    async def aclose(self) -> None:
        await self.http.aclose()

    # HTTP

    async def _get(self, path: str, params: list[tuple[str, str]] | None = None) -> dict[str, Any]:
        try:
            resp = await self.http.get(f"{self.url}/{path}", params=params, headers=self.headers, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise EmrUnavailable(f"{type(exc).__name__} reading {path.split('/')[0]}") from exc
        if resp.status_code in (404, 410):
            raise NotFound(path.split("/")[0])
        if resp.status_code >= 400:
            raise EmrUnavailable(f"HTTP {resp.status_code} reading {path.split('/')[0]}")
        return resp.json()

    async def _search(self, kind: str, params: list[tuple[str, str]]) -> list[dict[str, Any]]:
        bundle = await self._get(kind, params)
        return [e["resource"] for e in bundle.get("entry", []) if e["resource"]["resourceType"] == kind]

    async def _transaction(self, entries: list[dict[str, Any]]) -> list[str]:
        body = {"resourceType": "Bundle", "type": "transaction", "entry": entries}
        try:
            resp = await self.http.post(self.url, json=body, headers=self.headers, timeout=self.timeout)
        except httpx.ConnectError as exc:
            raise EmrUnavailable("could not connect to save the change") from exc
        except httpx.HTTPError as exc:
            # Sent, no answer: it may have been saved.
            raise WriteNotConfirmed(f"{type(exc).__name__} while saving") from exc
        if resp.status_code in (409, 412):
            raise OpeningTaken("the schedule changed before the booking was saved")
        if resp.status_code >= 500:
            raise WriteNotConfirmed(f"HTTP {resp.status_code} while saving")
        if resp.status_code >= 400:
            raise EmrUnavailable(f"HTTP {resp.status_code} while saving")
        return [e["response"].get("location", "") for e in resp.json()["entry"]]

    @staticmethod
    def _update(resource: dict[str, Any]) -> dict[str, Any]:
        version = resource["meta"]["versionId"]
        return {"resource": resource, "request": {
            "method": "PUT", "url": f"{resource['resourceType']}/{resource['id']}", "ifMatch": f'W/"{version}"'}}

    # Reading

    async def find_patient(self, first_name: str, last_name: str, birth_date: date) -> Patient | None:
        rows = await self._search("Patient", [("birthdate", birth_date.isoformat()), ("_count", "50")])
        people = []
        for r in rows:
            name = next((n for n in r.get("name", []) if n.get("family")), None)
            if name and r.get("birthDate") == birth_date.isoformat():
                people.append(Patient(r["id"], " ".join(name.get("given", [])), name["family"], birth_date))
        return pick_patient(first_name, last_name, people)

    async def openings(self, visit_type: str, start: datetime, end: datetime) -> list[Opening]:
        rows = await self._search("Slot", [
            ("status", "free"), ("service-type", f"{VISIT_SYSTEM}|{visit_type}"),
            ("start", f"ge{start.isoformat()}"), ("start", f"lt{end.isoformat()}"), ("_sort", "start"), ("_count", "60")])
        return [Opening(r["id"], datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]),
                        r["schedule"].get("display", "the clinician"), visit_type) for r in rows]

    async def appointments(self, patient_id: str, after: datetime) -> list[Appointment]:
        rows = await self._search("Appointment", [
            ("patient", f"Patient/{patient_id}"), ("status", "booked"), ("date", f"ge{after.isoformat()}"),
            ("_sort", "date"), ("_count", "20")])
        return [self._appointment(r) for r in rows]

    @staticmethod
    def _appointment(r: dict[str, Any]) -> Appointment:
        patient = clinician = ""
        for p in r["participant"]:
            ref = p["actor"].get("reference", "")
            if ref.startswith("Patient/"):
                patient = _ref_id(ref)
            elif ref.startswith("Practitioner/"):
                clinician = p["actor"].get("display", "")
        return Appointment(r["id"], patient, datetime.fromisoformat(r["start"]), clinician, _visit(r), r["status"])

    async def _free_slot(self, slot_id: str) -> dict[str, Any]:
        slot = await self._get(f"Slot/{slot_id}")
        if slot["status"] != "free":
            raise OpeningTaken("that time was just taken")
        return slot

    async def _confirm(self, appointment_id: str, *, patient_id: str, start: datetime, status: str) -> Appointment:
        """Read the appointment back and compare it with what we asked for."""
        try:
            saved = self._appointment(await self._get(f"Appointment/{appointment_id}"))
        except (EmrUnavailable, NotFound) as exc:
            raise WriteNotConfirmed("could not read the appointment back") from exc
        if saved.patient_id != patient_id or saved.start != start or saved.status != status:
            raise WriteNotConfirmed("the saved appointment does not match what was asked for")
        return saved

    # Writing

    async def book(self, patient_id: str, opening: Opening, note: str) -> Appointment:
        slot = await self._free_slot(opening.id)
        clinician = (await self._get(slot["schedule"]["reference"]))["actor"][0]
        appointment = {
            "resourceType": "Appointment", "status": "booked", "start": slot["start"], "end": slot["end"],
            "description": note[:200],
            "serviceType": [{"coding": [{"system": VISIT_SYSTEM, "code": opening.visit_type}]}],
            "slot": [{"reference": f"Slot/{slot['id']}"}],
            "participant": [{"actor": {"reference": f"Patient/{patient_id}"}, "status": "accepted"},
                            {"actor": clinician, "status": "accepted"}]}
        locations = await self._transaction([
            self._update({**slot, "status": "busy"}),
            {"resource": appointment, "request": {"method": "POST", "url": "Appointment"}}])
        # Locations may be absolute; the id sits just after the resource type.
        new_id = locations[1].split("Appointment/")[-1].split("/")[0]
        return await self._confirm(new_id, patient_id=patient_id, start=opening.start, status="booked")

    async def reschedule(self, appointment: Appointment, opening: Opening) -> Appointment:
        current = await self._get(f"Appointment/{appointment.id}")
        if current["status"] != "booked":
            raise NotFound("Appointment")
        old_slot = await self._get(current["slot"][0]["reference"])
        new_slot = await self._free_slot(opening.id)
        clinician = (await self._get(new_slot["schedule"]["reference"]))["actor"][0]
        moved = {**current, "start": new_slot["start"], "end": new_slot["end"], "slot": [{"reference": f"Slot/{new_slot['id']}"}],
                 "participant": [p for p in current["participant"] if p["actor"].get("reference", "").startswith("Patient/")]
                 + [{"actor": clinician, "status": "accepted"}]}
        await self._transaction([self._update({**new_slot, "status": "busy"}), self._update({**old_slot, "status": "free"}),
                                 self._update(moved)])
        return await self._confirm(appointment.id, patient_id=appointment.patient_id, start=opening.start, status="booked")

    async def cancel(self, appointment: Appointment, reason: str) -> Appointment:
        current = await self._get(f"Appointment/{appointment.id}")
        if current["status"] == "cancelled":
            return self._appointment(current)
        slot = await self._get(current["slot"][0]["reference"])
        await self._transaction([
            self._update({**current, "status": "cancelled", "cancelationReason": {"text": reason[:200]}}),
            self._update({**slot, "status": "free"})])
        return await self._confirm(appointment.id, patient_id=appointment.patient_id, start=appointment.start, status="cancelled")
