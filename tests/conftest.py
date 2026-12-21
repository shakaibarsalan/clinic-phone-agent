import asyncio
import os
import socket
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright

from clinic_agent.call import Call
from clinic_agent.config import load_clinic
from clinic_agent.emr.fhir import FhirEmr
from clinic_agent.emr.portal import PortalEmr
from clinic_agent.handoff import Handoffs
from clinic_agent.phone.simulated import SimulatedPhone
from clinic_agent.store import Store
from demo.data import DemoData
from demo.fhir_server.app import create_fhir_server
from demo.portal.app import create_portal

from .fakes import ScriptedModel

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("America/Chicago")
FIRST_DAY = date(2027, 1, 12)  # a Tuesday
NOW = datetime(2027, 1, 12, 8, 30, tzinfo=TZ)


@asynccontextmanager
async def serve(app):
    """Run an app on a free local port, for the browser to visit."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@pytest.fixture
def data():
    return DemoData(FIRST_DAY, TZ)


@pytest.fixture
async def fhir(data):
    """The FHIR client against the in-memory server. `emr.server` is the app, for its test knobs."""
    app = create_fhir_server(data)
    emr = FhirEmr("http://fhir.test/fhir", timeout=2, http=httpx.AsyncClient(transport=httpx.ASGITransport(app=app)))
    emr.server = app
    yield emr
    await emr.aclose()


@pytest.fixture(scope="session")
async def browser():
    async with async_playwright() as p:
        chromium = await p.chromium.launch()
        yield chromium
        await chromium.close()


@pytest.fixture
async def portal(data, browser):
    app = create_portal(data)
    async with serve(app) as url:
        emr = PortalEmr(url, username="demo", password="demo", tz=TZ, timeout=6, browser=browser)
        emr.server = app
        yield emr
        await emr.aclose()


@pytest.fixture
async def hapi():
    """A real HAPI FHIR server, loaded with a schedule of its own far in the future so runs don't collide."""
    url = os.environ.get("HAPI_URL")
    if not url:
        pytest.skip("set HAPI_URL to run against a HAPI FHIR server")
    async with httpx.AsyncClient(timeout=60) as http:
        bundle = DemoData(FIRST_DAY, TZ).fhir_bundle()
        # A slot must be free before an appointment that used it goes, so clear old test bookings first.
        old = (await http.get(f"{url}/Appointment", params={"_count": 200}, headers={"Cache-Control": "no-cache"})).json()
        for e in old.get("entry", []):
            (await http.delete(f"{url}/Appointment/{e['resource']['id']}")).raise_for_status()
        (await http.post(url, json=bundle, headers={"Content-Type": "application/fhir+json"})).raise_for_status()
    emr = FhirEmr(url, timeout=10)
    yield emr
    await emr.aclose()


@pytest.fixture
def week():
    return NOW, NOW + timedelta(days=7)


@pytest.fixture
def clinic(monkeypatch):
    return load_clinic(ROOT / "clinics" / "riverbend.yaml")


@pytest.fixture
def call_with(clinic, fhir):
    """Start a call: call_with(model replies..., staff={number: behaviour}, now=...)."""

    async def start(*replies, staff=None, now=NOW, emr=None, **kw):
        store = Store()
        handoffs = Handoffs(clinic, store, lambda: now)
        phone = SimulatedPhone(handoffs, staff)
        call = Call(call_id="call-1", caller="+15555550177", clinic=clinic, emr=emr or fhir, model=ScriptedModel(*replies),
                    phone=phone, store=store, handoffs=handoffs, clock=lambda: now, **kw)
        await call.start()
        return call

    return start
