"""Command line: check a clinic file, or play the caller in the terminal.

    clinic-agent check clinics/riverbend.yaml
    clinic-agent call clinics/riverbend.yaml --staff no_answer
    clinic-agent serve clinics/riverbend.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from .build import SetupError, build_emr, build_model
from .call import Call
from .config import REASON_LABELS, Clinic, load_clinic
from .emr.base import EmrError
from .handoff import Handoffs
from .phone.simulated import BEHAVIOURS, SimulatedPhone
from .spoken import spoken_time
from .store import Store


def load_env(path: Path = Path(".env")) -> None:
    if path.exists():
        for line in path.read_text().splitlines():
            key, eq, value = line.partition("=")
            if eq and not key.strip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


async def check(clinic: Clinic) -> int:
    """What you'd want to know before pointing a clinic's number at this."""
    print(f"{clinic.name} ({clinic.timezone})")
    now = datetime.now(clinic.tz)
    print(f"  open right now: {'yes' if clinic.is_open(now) else 'no'}")
    print("  who picks up:")
    for reason, route in clinic.routes.items():
        closed = " then ".join(route.closed) or "nobody, callback saved"
        print(f"    {REASON_LABELS[reason]:<40} open: {' then '.join(route.open):<24} closed: {closed}")
    problems = 0
    try:
        emr = build_emr(clinic)
        try:
            for visit in clinic.visit_types:
                rows = await emr.openings(visit.id, now, now + timedelta(days=7))
                first = f"first opening {spoken_time(rows[0].start.astimezone(clinic.tz))}" if rows else "nothing free in the next 7 days"
                print(f"  schedule ({clinic.emr.kind}): {visit.label}: {first}")
        finally:
            await emr.aclose()
    except (EmrError, SetupError) as exc:
        problems += 1
        print(f"  schedule ({clinic.emr.kind}): PROBLEM: {exc}")
    return 1 if problems else 0


async def simulate(clinic: Clinic, staff: str, db: str) -> int:
    model = build_model()
    emr = build_emr(clinic, model)
    store = Store(db)

    def clock() -> datetime:
        return datetime.now(clinic.tz)

    handoffs = Handoffs(clinic, store, clock)

    async def speak(text: str) -> None:
        print(f"\n  agent: {text}")

    phone = SimulatedPhone(handoffs, default=staff, on_say=speak)
    call = Call(call_id=f"sim-{clock():%Y%m%d%H%M%S}", caller="+15555550177", clinic=clinic, emr=emr, model=model, phone=phone,
                store=store, handoffs=handoffs, clock=clock)
    print(f"Calling {clinic.name}. You are the caller; an empty line hangs up.")
    try:
        await call.start()
        await speak(clinic.greeting)
        while call.state == "talking":
            line = (await asyncio.to_thread(input, "\n  you:   ")).strip()
            if not sys.stdin.isatty():
                print(line)  # piped in, so nobody has seen it yet
            if not line:
                call.hung_up()
                break
            await call.hear(line)
    except EOFError:
        call.hung_up()
    finally:
        await emr.aclose()
    print("\n--- what the clinic sees ---")
    for h in store.handoffs(call_id=call.id):
        tries = ", ".join(f"{n} {r}" for n, r in store.attempts(h.id)) or "nobody on this line at this hour"
        print(f"handoff {h.id}: {h.reason} ({h.urgency}), decided by {h.decided_by}: {h.status}\n  rang: {tries}")
    for number, heard in phone.whispers:
        print(f"  {number} heard: {heard}")
    for c in store.open_callbacks():
        print(f"callback {c.id}: {c.phone}, {c.best_time or 'no time given'}, promised {c.promised}\n  about: {c.about}")
    for kind, appointment in store.changes(call.id):
        print(f"schedule: {kind} {appointment}")
    print(f"call: {store.outcome(call.id)}")
    return 0


def serve(clinic: Clinic, db: str, port: int) -> int:
    import uvicorn

    from .app import Service, Settings, create_app

    needed = ("PUBLIC_URL", "TWILIO_AUTH_TOKEN", "STAFF_PASSWORD")
    if missing := [n for n in needed if not os.environ.get(n)]:
        raise SetupError(f"set {', '.join(missing)} (see .env.example)")
    if not os.environ["PUBLIC_URL"].startswith("https://"):
        raise SetupError("PUBLIC_URL must start with https://")
    model = build_model()
    service = Service(clinic, build_emr(clinic, model), model, Store(db), Settings(*(os.environ[n] for n in needed)),
                      lambda: datetime.now(clinic.tz))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs whole URLs, and FHIR searches carry birth dates
    uvicorn.run(create_app(service), host="127.0.0.1", port=port, access_log=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    load_env()
    ap = argparse.ArgumentParser(prog="clinic-agent", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="validate a clinic file and try its schedule")
    p.add_argument("clinic", type=Path)
    p = sub.add_parser("call", help="a simulated call: you type, the agent answers")
    p.add_argument("clinic", type=Path)
    p.add_argument("--staff", choices=BEHAVIOURS, default="accepts", help="what happens when staff are rung")
    p.add_argument("--db", default=":memory:")
    p = sub.add_parser("serve", help="answer real calls through Twilio, and show staff their callbacks at /staff")
    p.add_argument("clinic", type=Path)
    p.add_argument("--db", default="calls.db")
    p.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    try:
        clinic = load_clinic(args.clinic)
        if args.command == "serve":
            return serve(clinic, args.db, args.port)
        return asyncio.run(check(clinic) if args.command == "check" else simulate(clinic, args.staff, args.db))
    except (ValidationError, SetupError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
