"""Scheduling through a clinic's web portal, for systems that have no API.

A headless browser stays signed in between calls, so a lookup is a page load or
two while the patient is on the line. Rules it follows:

- every operation has a time budget; a slow page becomes a clear failure the
  agent can act on, not dead air;
- before submitting, check that the page shows the time we mean to book;
- after submitting, open the patient's own page and look for the change there.
  Landing on a success page is not proof;
- once a form has been submitted, a timeout means "unknown", never "failed",
  because trying again could book twice.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.async_api import Browser, BrowserContext, Locator, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from .base import (
    Appointment,
    EmrError,
    EmrUnavailable,
    NotFound,
    Opening,
    OpeningTaken,
    Patient,
    WriteNotConfirmed,
)
from .find_control import ControlFinder
from .names import pick_patient

log = logging.getLogger(__name__)

VISIT_LABELS = {"annual_physical": "Annual physical", "follow_up": "Follow-up", "sick_visit": "Sick visit"}
VISIT_IDS = {label: vid for vid, label in VISIT_LABELS.items()}
MAX_DAYS = 6  # schedule pages opened for one search
ENOUGH = 12

READ_TABLE = """(table) => {
  const rows = [...table.rows], heads = [...rows[0].cells].map(c => c.innerText.trim());
  return rows.slice(1).map(r => {
    const out = {};
    [...r.cells].forEach((c, i) => { out[heads[i]] = c.innerText.trim(); });
    out._href = r.querySelector('a')?.getAttribute('href') || '';
    return out;
  });
}"""


@dataclass
class Operation:
    page: Page
    submitted: bool = False


class PortalEmr:
    name = "portal"

    def __init__(self, url: str, *, username: str, password: str, tz: ZoneInfo, timeout: float = 12.0,
                 finder: ControlFinder | None = None, at_once: int = 4, browser: Browser | None = None):
        self.url = url.rstrip("/")
        self.username, self.password = username, password
        self.tz = tz
        self.timeout = timeout
        self.finder = finder
        self.renamed: dict[tuple[str, str], str] = {}
        self._gate = asyncio.Semaphore(at_once)
        self._start_lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self._playwright = None
        self._browser = browser  # share one between clinics, each with its own cookies; it stays open after aclose
        self._shared = browser is not None
        self._context: BrowserContext | None = None

    # Browser

    async def _ready(self) -> BrowserContext:
        async with self._start_lock:
            if not self._shared and (self._browser is None or not self._browser.is_connected()):
                self._playwright = self._playwright or await async_playwright().start()
                self._browser = await self._playwright.chromium.launch()
                self._context = None
            if self._context is None:
                assert self._browser
                self._context = await self._browser.new_context()
                await self._context.route("**/*", lambda route: route.abort()
                                          if route.request.resource_type in ("image", "font", "media") else route.continue_())
        assert self._context
        return self._context

    async def aclose(self) -> None:
        if self._context:
            await self._context.close()
        if self._browser and not self._shared:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        self._browser = self._playwright = self._context = None

    async def warm_up(self) -> None:
        """Start the browser and sign in, so the first caller doesn't wait for it."""
        async with self._operation() as op:
            await self._open(op, "/patients")

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[Operation]:
        async with self._gate:
            page = await (await self._ready()).new_page()
            op = Operation(page)
            try:
                async with asyncio.timeout(self.timeout):
                    yield op
            except (TimeoutError, PlaywrightError) as exc:
                what = "timed out" if isinstance(exc, TimeoutError) else str(exc).splitlines()[0]
                if op.submitted:
                    raise WriteNotConfirmed(f"after submitting: {what}") from exc
                raise EmrUnavailable(what) from exc
            finally:
                await page.close()

    async def _open(self, op: Operation, path: str) -> None:
        for _ in range(2):
            resp = await op.page.goto(self.url + path, wait_until="domcontentloaded")
            if resp and resp.status >= 500:
                raise EmrUnavailable(f"HTTP {resp.status}")
            if resp and resp.status == 404:
                raise NotFound(path.split("/")[1])
            if not op.page.url.startswith(f"{self.url}/login"):
                return
            await self._sign_in(op)
        raise EmrUnavailable("the portal keeps asking us to sign in")

    async def _sign_in(self, op: Operation) -> None:
        async with self._login_lock:
            page = op.page
            await page.get_by_label("User name").fill(self.username)
            await page.get_by_label("Password").fill(self.password)
            await page.get_by_role("button", name="Sign in").click()
            await page.wait_for_load_state("domcontentloaded")
            if await page.get_by_role("alert").count():
                raise EmrUnavailable("the portal rejected our sign-in")

    async def _control(self, page: Page, role: str, name: str, *, may_search: bool = True) -> Locator:
        """A button or text box by its visible name, looking for a renamed one if it is missing."""
        wanted = self.renamed.get((role, name), name)
        found = page.get_by_role(role, name=wanted, exact=True)
        if await found.count() == 1:
            return found
        if may_search and self.finder:
            names = [n for n in await page.get_by_role(role).evaluate_all(
                "els => els.map(e => (e.labels?.[0]?.innerText || e.getAttribute('aria-label') || e.innerText || '').trim())") if n]
            new_name = await self.finder.pick(old_name=name, role=role, page_title=await page.title(), names=names)
            if new_name:
                self.renamed[(role, name)] = new_name
                return page.get_by_role(role, name=new_name, exact=True)
        raise EmrUnavailable(f"no {role} named {name!r} on {await page.title()!r}")

    async def _press(self, op: Operation, name: str, *, writes: bool = False, may_search: bool = True) -> None:
        button = await self._control(op.page, "button", name, may_search=may_search)
        op.submitted = op.submitted or writes
        await button.click()
        await op.page.wait_for_load_state("domcontentloaded")

    async def _table(self, page: Page, label: str) -> list[dict[str, str]]:
        return await page.get_by_role("table", name=label, exact=True).evaluate(READ_TABLE)

    async def _alert(self, page: Page) -> str:
        box = page.get_by_role("alert")
        return (await box.inner_text()) if await box.count() else ""

    def _when(self, day: str, clock: str) -> datetime:
        return datetime.strptime(f"{day} {clock}", "%m/%d/%Y %I:%M %p").replace(tzinfo=self.tz)

    # Reading

    async def find_patient(self, first_name: str, last_name: str, birth_date: date) -> Patient | None:
        async with self._operation() as op:
            await self._open(op, "/patients")
            await (await self._control(op.page, "textbox", "Date of birth")).fill(birth_date.strftime("%m/%d/%Y"))
            await self._press(op, "Search")
            if problem := await self._alert(op.page):
                raise EmrUnavailable(problem)
            rows = await self._table(op.page, "Results")
        return pick_patient(first_name, last_name, [
            Patient(r["Patient number"], r["First name"], r["Last name"], birth_date) for r in rows
            if r["Date of birth"] == birth_date.strftime("%m/%d/%Y")])

    async def openings(self, visit_type: str, start: datetime, end: datetime) -> list[Opening]:
        found: list[Opening] = []
        async with self._operation() as op:
            day, opened = start.astimezone(self.tz).date(), 0
            while day <= end.astimezone(self.tz).date() and opened < MAX_DAYS and len(found) < ENOUGH:
                if day.weekday() < 6:
                    await self._open(op, "/schedule")
                    await (await self._control(op.page, "textbox", "Day")).fill(day.strftime("%m/%d/%Y"))
                    await self._press(op, "Show day")
                    opened += 1
                    for r in await self._table(op.page, "Day"):
                        at = self._when(day.strftime("%m/%d/%Y"), r["Time"])
                        if r["State"] == "Open" and VISIT_LABELS[visit_type] in r["Visit types"] and start <= at < end:
                            found.append(Opening(r["_href"].split("/")[-1], at, at + timedelta(minutes=30), r["Clinician"], visit_type))
                day += timedelta(days=1)
        return found

    async def appointments(self, patient_id: str, after: datetime) -> list[Appointment]:
        async with self._operation() as op:
            rows = await self._patient_rows(op, patient_id)
        return [a for a in rows if a.status == "booked" and a.start >= after]

    async def _patient_rows(self, op: Operation, patient_id: str) -> list[Appointment]:
        await self._open(op, f"/patients/{patient_id}")
        return [Appointment(r["Appointment"], patient_id, self._when(r["Date"], r["Time"]), r["Clinician"],
                            VISIT_IDS[r["Visit type"]], r["Status"]) for r in await self._table(op.page, "Appointments")]

    # Writing

    async def _read_back(self, op: Operation, patient_id: str, *, start: datetime, status: str, appointment_id: str | None = None) -> Appointment:
        try:
            rows = await self._patient_rows(op, patient_id)
        except EmrError as exc:
            raise WriteNotConfirmed("could not open the patient's page to check") from exc
        for a in rows:
            if a.start == start and a.status == status and appointment_id in (None, a.id):
                return a
        raise WriteNotConfirmed("the change is not on the patient's page")

    async def _open_slot(self, op: Operation, opening: Opening, query: str = "") -> None:
        await self._open(op, f"/slots/{opening.id}{query}")
        expected = f"{opening.start.astimezone(self.tz):%m/%d/%Y %I:%M %p}, {opening.clinician}"
        shown = await op.page.get_by_role("heading", level=1).inner_text()
        if shown != expected:
            raise EmrUnavailable("the portal opened a different time than the one we chose")

    async def _refused(self, op: Operation) -> None:
        if problem := await self._alert(op.page):
            op.submitted = False  # it told us it did nothing
            raise OpeningTaken(problem) if "no longer available" in problem else EmrUnavailable(problem)

    async def book(self, patient_id: str, opening: Opening, note: str) -> Appointment:
        async with self._operation() as op:
            await self._open_slot(op, opening)
            await (await self._control(op.page, "textbox", "Patient number")).fill(patient_id)
            await (await self._control(op.page, "combobox", "Visit type")).select_option(label=VISIT_LABELS[opening.visit_type])
            await (await self._control(op.page, "textbox", "Notes")).fill(note[:200])
            await self._press(op, "Book appointment", writes=True)
            await self._refused(op)
            return await self._read_back(op, patient_id, start=opening.start, status="booked")

    async def reschedule(self, appointment: Appointment, opening: Opening) -> Appointment:
        async with self._operation() as op:
            await self._open_slot(op, opening, f"?move={appointment.id}")
            await self._press(op, "Move appointment", writes=True)
            await self._refused(op)
            return await self._read_back(op, appointment.patient_id, start=opening.start, status="booked", appointment_id=appointment.id)

    async def cancel(self, appointment: Appointment, reason: str) -> Appointment:
        async with self._operation() as op:
            await self._open(op, f"/appointments/{appointment.id}")
            await (await self._control(op.page, "textbox", "Notes")).fill(reason[:200])
            await self._press(op, "Cancel appointment", writes=True, may_search=False)
            return await self._read_back(op, appointment.patient_id, start=appointment.start, status="cancelled", appointment_id=appointment.id)
