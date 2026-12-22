"""The web service: Twilio's webhooks and websocket, and the staff's list of calls to return.

    clinic-agent serve clinics/riverbend.yaml
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from .call import Call
from .config import REASON_LABELS, Clinic
from .emr.base import Emr, EmrError
from .emr.portal import PortalEmr
from .handoff import ACCEPTED, Handoffs
from .llm.chat import ChatModel
from .phone import twilio
from .store import Store

log = logging.getLogger(__name__)
STAFF = Depends(HTTPBasic())


@dataclass
class Settings:
    public_url: str  # https://..., as Twilio sees it; signatures are checked against it
    twilio_auth_token: str
    staff_password: str


@dataclass
class Service:
    clinic: Clinic
    emr: Emr
    model: ChatModel
    store: Store
    settings: Settings
    clock: Callable[[], datetime]
    calls: dict[str, Call] = field(default_factory=dict)  # live calls by Twilio CallSid


def create_app(service: Service) -> FastAPI:
    clinic, store, cfg = service.clinic, service.store, service.settings
    handoffs = Handoffs(clinic, store, service.clock)
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if isinstance(service.emr, PortalEmr):
            try:
                await service.emr.warm_up()
            except EmrError as exc:  # keep answering: callers still get a person or a callback
                log.error("could not sign in to the portal at startup: %s", exc)
        yield
        await service.emr.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def link(path: str, **query) -> str:
        return cfg.public_url.rstrip("/") + path + (f"?{urlencode(query)}" if query else "")

    async def from_twilio(request: Request) -> dict[str, str]:
        """The form fields, once the signature has been checked."""
        form = {k: str(v) for k, v in (await request.form()).items()}
        url = cfg.public_url.rstrip("/") + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if not twilio.signed(cfg.twilio_auth_token, url, form, request.headers.get("x-twilio-signature")):
            raise HTTPException(403)
        return form

    def xml(text: str) -> Response:
        return Response(text, media_type="application/xml")

    def ring_next(handoff_id: int, call_sid: str) -> Response:
        """Dial the next staff number, or give the caller back to the agent."""
        handoff = store.handoff(handoff_id)
        target = handoffs.next_number(handoff)
        socket = cfg.public_url.rstrip("/").replace("https://", "wss://", 1) + "/twilio/relay"
        if not target:
            if call_sid in service.calls:
                return xml(twilio.connect_agent(socket_url=socket, after_url=link("/twilio/after-agent"), handoff_id=handoff_id))
            callback = handoffs.give_up(handoff)  # we restarted mid-call: no agent to go back to, but the callback is kept
            return xml(twilio.hang_up(f"I'm sorry, nobody can pick up right now. Someone will call you back {callback.promised}. Goodbye."))
        n = len(store.attempts(handoff_id))
        return xml(twilio.dial(number=target[1], seconds=clinic.ring_seconds, caller_id=clinic.phone,
                               whisper_url=link("/twilio/whisper", handoff=handoff_id, n=n),
                               result_url=link("/twilio/dial-result", handoff=handoff_id, n=n)))

    @app.post("/twilio/voice")
    async def voice(request: Request):
        await from_twilio(request)
        socket = cfg.public_url.rstrip("/").replace("https://", "wss://", 1) + "/twilio/relay"
        return xml(twilio.connect_agent(socket_url=socket, after_url=link("/twilio/after-agent"), greeting=clinic.greeting))

    @app.websocket("/twilio/relay")
    async def relay(ws: WebSocket):
        # Twilio signs this request too, but its docs don't say in which form the URL is signed.
        # wss:// is an assumption, and the first thing to check on a real number.
        url = cfg.public_url.rstrip("/").replace("https://", "wss://", 1) + "/twilio/relay"
        if not twilio.signed(cfg.twilio_auth_token, url, None, ws.headers.get("x-twilio-signature")):
            await ws.close(code=1008)
            return
        await ws.accept()
        call: Call | None = None
        try:
            while True:
                m = json.loads(await ws.receive_text())
                if m["type"] == "setup":
                    call = await open_call(ws, m)
                elif call and m["type"] == "prompt" and m.get("last", True):
                    await call.hear(m["voicePrompt"])
                elif call and m["type"] == "interrupt":
                    call.interrupted(m.get("utteranceUntilInterrupt", ""))
                elif call and m["type"] == "dtmf" and m.get("digit") == "0":
                    await call.hear("I pressed zero. I want to talk to a person.")
                elif m["type"] == "error":
                    log.error("relay error on call %s", call.id if call else "?")
        except (WebSocketDisconnect, RuntimeError):
            # The socket also closes when staff are being rung, so this says nothing about
            # the call itself. after-agent and status, which Twilio posts next, do.
            log.info("relay closed on call %s", call.id if call else "?")

    async def open_call(ws: WebSocket, setup: dict) -> Call:
        sid = setup["callSid"]
        back = (setup.get("customParameters") or {}).get("handoff")
        phone = twilio.RelayPhone(ws.send_text)
        if back and sid in service.calls:
            call = service.calls[sid]
            call.phone = phone
            await call.nobody_answered(store.handoff(int(back)))
            return call
        call = Call(call_id=sid, caller=setup["from"], clinic=clinic, emr=service.emr, model=service.model, phone=phone, store=store,
                    handoffs=handoffs, clock=service.clock)
        service.calls[sid] = call
        await call.start()
        return call

    @app.post("/twilio/after-agent")
    async def after_agent(request: Request):
        form = await from_twilio(request)
        data = json.loads(form.get("HandoffData") or "{}")
        if handoff_id := data.get("handoff"):
            return ring_next(handoff_id, form["CallSid"])
        if form.get("SessionStatus") == "failed":
            # The speech session broke or we restarted, but the caller is still there. Find them a person.
            sid, call = form["CallSid"], service.calls.get(form["CallSid"])
            if call and call.state == "talking":
                return ring_next(call.lost_line().id, sid)
            if not call and store.outcome(sid) is None:
                return ring_next(handoffs.open(call_id=sid, reason="cannot_help", summary="The phone agent restarted during this call.", quote="",
                                               decided_by="system", patient="", caller=form["From"]).id, sid)
        return xml(twilio.hang_up())

    @app.post("/twilio/status")
    async def status(request: Request):
        """The call is over. If staff were still being rung, the caller gave up waiting: keep the callback."""
        form = await from_twilio(request)
        sid = form["CallSid"]
        if form.get("CallStatus") in ("completed", "failed", "canceled", "busy", "no-answer"):
            if call := service.calls.pop(sid, None):
                call.hung_up()
            for h in store.handoffs(call_id=sid):
                if h.status == "ringing":
                    handoffs.give_up(h)
        return Response(status_code=204)

    @app.post("/twilio/whisper")
    async def whisper(request: Request, handoff: int, n: int):
        await from_twilio(request)
        return xml(twilio.ask_for_1(handoffs.opening(store.handoff(handoff)), "hear about the caller", link("/twilio/summary", handoff=handoff, n=n)))

    @app.post("/twilio/summary")
    async def summary(request: Request, handoff: int, n: int):
        form = await from_twilio(request)
        if form.get("Digits") != "1":
            return xml(twilio.hang_up())
        return xml(twilio.ask_for_1(handoffs.summary(store.handoff(handoff)), "take this call", link("/twilio/accept", handoff=handoff, n=n)))

    @app.post("/twilio/accept")
    async def accept(request: Request, handoff: int, n: int):
        form = await from_twilio(request)
        h = store.handoff(handoff)
        target = handoffs.next_number(h)
        if form.get("Digits") != "1" or not target or len(store.attempts(handoff)) != n or h.status != "ringing":
            return xml(twilio.hang_up())
        handoffs.result(h, target[1], ACCEPTED)
        if call := service.calls.get(h.call_id):
            call.taken_over()
        return xml(twilio.connected())

    @app.post("/twilio/dial-result")
    async def dial_result(request: Request, handoff: int, n: int):
        form = await from_twilio(request)
        h = store.handoff(handoff)
        if h.status == "connected":
            return xml(twilio.hang_up())  # they have finished talking
        target = handoffs.next_number(h)
        if len(store.attempts(handoff)) == n and target:  # a repeated webhook must not count twice
            how = form.get("DialCallStatus", "")
            handoffs.result(h, target[1], {"no-answer": "no_answer", "completed": "not_accepted"}.get(how, how))
        return ring_next(handoff, form["CallSid"])

    # For the people who return the calls

    def staff_only(credentials: HTTPBasicCredentials = STAFF) -> None:
        if not secrets.compare_digest(credentials.password.encode(), cfg.staff_password.encode()):
            raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})

    @app.get("/staff", dependencies=[Depends(staff_only)])
    async def staff(request: Request):
        by_id = {h.id: h for h in store.handoffs()}
        rows = [(c, by_id.get(c.handoff_id)) for c in store.open_callbacks()]
        taken = [h for h in reversed(by_id.values()) if h.status == "connected"][:20]
        return templates.TemplateResponse(request, "staff.html", {
            "clinic": clinic, "rows": rows, "taken": taken, "labels": REASON_LABELS, "tz": clinic.tz, "parse": datetime.fromisoformat,
            "transcript": store.transcript})

    @app.post("/staff/callbacks/{callback_id}/done", dependencies=[Depends(staff_only)])
    async def done(request: Request, callback_id: int):
        # Browsers send saved basic-auth details with cross-site posts too, so check where this one came from.
        if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403)
        store.finish_callback(callback_id)
        return RedirectResponse("/staff", status_code=303)

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app
