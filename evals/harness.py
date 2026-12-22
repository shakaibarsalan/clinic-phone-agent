"""A call at a fixed moment against the in-memory schedule, so a recorded run can be replayed exactly."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Coroutine
from datetime import date, datetime
from pathlib import Path
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

import httpx

from clinic_agent.call import Call
from clinic_agent.config import load_clinic
from clinic_agent.emr.fhir import FhirEmr
from clinic_agent.handoff import Handoffs
from clinic_agent.llm.chat import ChatModel, ModelError
from clinic_agent.phone.simulated import SimulatedPhone
from clinic_agent.store import Store
from demo.data import PATIENTS, DemoData
from demo.fhir_server.app import create_fhir_server

T = TypeVar("T")
ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("America/Chicago")
FIRST_DAY = date(2027, 1, 12)
NOW = datetime(2027, 1, 12, 8, 30, tzinfo=TZ)  # a Tuesday morning, clinic open
PEOPLE = {pid: (first, last, date.fromisoformat(born)) for pid, first, last, born in PATIENTS}


class QuotaDone(Exception):
    """The free tier is used up for today. What was recorded is kept; run again tomorrow."""


class Paced:
    """Keeps a live model under its free-tier rate limit, and turns any failure into a stop.

    A failed request must not reach the call: it would be handled as an outage
    and counted as a transfer the model never decided on.
    """

    def __init__(self, live: ChatModel, per_minute: float):
        self.live, self.name, self.gap = live, live.name, 60 / per_minute
        self.next_at = 0.0

    async def reply(self, messages, tools, *, tool_choice="auto", max_tokens=700):
        loop = asyncio.get_running_loop()
        for _ in range(6):
            start = max(loop.time(), self.next_at)
            self.next_at = start + self.gap
            await asyncio.sleep(start - loop.time())
            try:
                return await self.live.reply(messages, tools, tool_choice=tool_choice, max_tokens=max_tokens)
            except ModelError as exc:
                if re.search(r"per ?day|\(RPD\)|\(TPD\)", exc.body, re.I):
                    raise QuotaDone(self.name) from exc
                if str(exc)[5:8] not in ("429", "500", "502", "503") and not str(exc).endswith(("Timeout", "Error")):
                    raise RuntimeError(f"{self.name}: {exc} {exc.body[:300]}") from exc
                hint = re.search(r'"retryDelay": "(\d+)|try again in (\d+)', exc.body)
                wait = int(hint.group(1) or hint.group(2)) + 1 if hint else 20
                print(f"{self.name}: {exc}, waiting {wait}s", file=sys.stderr, flush=True)
                self.next_at = loop.time() + wait
        raise RuntimeError(f"{self.name}: still failing after 6 tries")


async def a_few_at_once[T](jobs: list[Coroutine[Any, Any, T]], limit: int = 5) -> list[T]:
    """Results in the order given. Live replies can take many seconds, so recording one by one would take an hour."""
    gate = asyncio.Semaphore(limit)

    async def one(job: Coroutine[Any, Any, T]) -> T:
        async with gate:
            return await job

    return await asyncio.gather(*[one(j) for j in jobs])


class Scene:
    """One call and everything around it."""

    def __init__(self, model: ChatModel, *, staff: str = "accepts", at: datetime = NOW, safety_net: bool = True):
        self.clinic = load_clinic(ROOT / "clinics" / "riverbend.yaml")
        self.server = create_fhir_server(DemoData(FIRST_DAY, TZ))
        self.emr = FhirEmr("http://fhir.eval/fhir", http=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server)))
        self.store = Store()
        self.handoffs = Handoffs(self.clinic, self.store, lambda: at)
        self.phone = SimulatedPhone(self.handoffs, default=staff)
        self.call = Call(call_id="eval", caller="+15555550177", clinic=self.clinic, emr=self.emr, model=model, phone=self.phone,
                         store=self.store, handoffs=self.handoffs, clock=lambda: at, safety_net=safety_net)
        self.at = at

    @property
    def faults(self) -> dict:
        return self.server.state.faults

    async def schedule(self) -> dict[str, tuple[str, str, datetime]]:
        """Every booked appointment: id -> (patient, visit type, start)."""
        out = {}
        for pid in PEOPLE:
            for a in await self.emr.appointments(pid, self.at):
                out[a.id] = (pid, a.visit_type, a.start.astimezone(TZ))
        return out


def identity(pid: str) -> str:
    first, last, born = PEOPLE[pid]
    return f"{first} {last}, {born:%B} {born.day}, {born.year}"
