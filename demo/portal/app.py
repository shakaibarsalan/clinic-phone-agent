"""A stand-in for a clinic system with no API: only web pages, behind a login.

It behaves like the ones that are awkward to automate: US dates, a schedule
page per day, forms that post and redirect, and a session that expires. Two
knobs let the tests change it under the agent: `relabelled` renames controls the
way a vendor update would, and `delay` makes every page slow.

    python -m demo.portal        # http://localhost:8091  (demo / demo)
"""

from __future__ import annotations

import asyncio
import itertools
import secrets
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from demo.data import CLINICIANS, PATIENTS, BookingRow, DemoData

VISIT_LABELS = {"annual_physical": "Annual physical", "follow_up": "Follow-up", "sick_visit": "Sick visit"}
LABELS = {
    "search": "Search", "dob": "Date of birth", "show_day": "Show day", "book": "Book appointment",
    "cancel": "Cancel appointment", "move": "Move appointment", "patients": "Patients", "schedule": "Schedule",
    "patient_id": "Patient number", "visit": "Visit type", "notes": "Notes", "day": "Day",
}
RELABELLED = {**LABELS, "search": "Find patients", "dob": "Birth date (MM/DD/YYYY)", "show_day": "Go to date", "book": "Save booking"}


def create_portal(data: DemoData, username: str = "demo", password: str = "demo") -> FastAPI:
    app = FastAPI()
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    sessions: set[str] = set()
    ids = itertools.count(501)
    people = {pid: {"id": pid, "first": f, "last": last, "dob": date.fromisoformat(d)} for pid, f, last, d in PATIENTS}
    app.state.data = data
    app.state.sessions = sessions
    app.state.knobs = {"delay": 0.0, "relabelled": False, "lose_writes": False, "down": False}
    app.state.page_views = 0

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        labels = RELABELLED if app.state.knobs["relabelled"] else LABELS
        return templates.TemplateResponse(request, name, {"L": labels, "visits": VISIT_LABELS, "clinicians": CLINICIANS, **ctx})

    @app.middleware("http")
    async def gate(request: Request, call_next):
        app.state.page_views += 1
        if app.state.knobs["down"]:
            return HTMLResponse("<h1>Service unavailable</h1>", status_code=503)
        if app.state.knobs["delay"]:
            await asyncio.sleep(app.state.knobs["delay"])
        if request.url.path != "/login" and request.cookies.get("sid") not in sessions:
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    @app.get("/login")
    async def login_page(request: Request):
        return page(request, "login.html", error="")

    @app.post("/login")
    async def login(request: Request, user: str = Form(), secret: str = Form()):
        if (user, secret) != (username, password):
            return page(request, "login.html", error="Wrong user name or password.")
        sid = secrets.token_urlsafe(16)
        sessions.add(sid)
        resp = RedirectResponse("/patients", status_code=303)
        resp.set_cookie("sid", sid, httponly=True)
        return resp

    @app.get("/patients")
    async def patients(request: Request, dob: str = ""):
        rows, error = None, ""
        if dob:
            try:
                wanted = datetime.strptime(dob, "%m/%d/%Y").date()
                rows = [p for p in people.values() if p["dob"] == wanted]
            except ValueError:
                error = "Enter the date as MM/DD/YYYY."
        return page(request, "patients.html", rows=rows, dob=dob, error=error)

    def booking_view(b: BookingRow) -> dict:
        s = data.slots[b.slot_id]
        return {"id": b.id, "status": b.status, "visit": b.visit_type, "start": s.start, "clinician": CLINICIANS[s.clinician],
                "patient": people[b.patient_id], "note": b.note}

    @app.get("/patients/{pid}")
    async def patient(request: Request, pid: str):
        rows = sorted((booking_view(b) for b in data.bookings.values() if b.patient_id == pid), key=lambda r: r["start"])
        return page(request, "patient.html", p=people[pid], rows=rows)

    @app.get("/schedule")
    async def schedule(request: Request, day: str = "", move: str = ""):
        rows, error = [], ""
        if day:
            try:
                wanted = datetime.strptime(day, "%m/%d/%Y").date()
                rows = sorted((s for s in data.slots.values() if s.start.date() == wanted), key=lambda s: (s.start, s.clinician))
            except ValueError:
                error = "Enter the date as MM/DD/YYYY."
        return page(request, "schedule.html", rows=rows, day=day, move=move, error=error)

    @app.get("/slots/{sid}")
    async def slot(request: Request, sid: str, move: str = ""):
        return page(request, "slot.html", s=data.slots[sid], move=move, error="")

    @app.post("/slots/{sid}")
    async def book(request: Request, sid: str, patient_id: str = Form(""), visit: str = Form(""), notes: str = Form(""), move: str = Form("")):
        s = data.slots[sid]
        if not s.free:
            return page(request, "slot.html", s=s, move=move, error="This time is no longer available.")
        if app.state.knobs["lose_writes"]:
            return RedirectResponse(f"/appointments/{move or 'appt-1'}", status_code=303)
        if move:
            booking = data.bookings[move]
            data.slots[booking.slot_id].free = True
            booking.slot_id = sid
        else:
            if patient_id not in people or visit not in s.visits:
                return page(request, "slot.html", s=s, move=move, error="Check the patient number and visit type.")
            booking = BookingRow(f"appt-{next(ids)}", patient_id, sid, visit, note=notes)
            data.bookings[booking.id] = booking
        s.free = False
        return RedirectResponse(f"/appointments/{booking.id}", status_code=303)

    @app.get("/appointments/{bid}")
    async def appointment(request: Request, bid: str):
        if bid not in data.bookings:
            return HTMLResponse("<h1>Not found</h1>", status_code=404)
        return page(request, "appointment.html", a=booking_view(data.bookings[bid]))

    @app.post("/appointments/{bid}/cancel")
    async def cancel(request: Request, bid: str, notes: str = Form("")):
        booking = data.bookings[bid]
        if not app.state.knobs["lose_writes"]:
            booking.status, booking.note = "cancelled", notes
            data.slots[booking.slot_id].free = True
        return RedirectResponse(f"/appointments/{bid}", status_code=303)

    return app
