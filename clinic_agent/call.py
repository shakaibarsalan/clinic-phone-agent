"""One phone call, from greeting to goodbye or handoff.

The model runs the conversation and decides when to call transfer_to_person.
Around it, plain code makes sure of a few things: a red flag the model did not
act on is transferred anyway, a change that could not be confirmed always goes
to a person, and if the model itself fails the caller gets a person too.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import ValidationError

from .config import Clinic
from .emr.base import Emr
from .handoff import Handoffs, said_by_caller
from .llm.chat import ChatModel, ModelError
from .phone.base import Phone
from .prompt import system_prompt
from .safety import RedFlag, mentions_self_harm, red_flag
from .spoken import times_in
from .store import Handoff, Store
from .tools import CallbackDetails, Desk, Transfer, tool_specs

log = logging.getLogger(__name__)

MAX_STEPS = 8  # model replies per caller turn
MAX_HANDOFFS = 3  # tries at reaching a person in one call; emergencies don't count
FILLER_AFTER = 1.5  # seconds of silence before saying we're still here
PROMISE = re.compile(r"\b(?:connect|transfer|put) you (?:to|with|through|over)\b|\b(?:get|find) (?:you )?(?:someone|somebody|a person|a nurse)\b"
                     r"|\btransferring you\b|\bplease hold\b", re.I)
CLAIM = re.compile(r"\b(?:I(?:'ve| have)|you(?:'re| are|'ve been| have been)|(?:is|are|has|have) (?:now |been |you )*|(?:it's|that's)(?: been)?|all)\s*(?:now |all |just )*"
                   r"(?:booked|moved|rescheduled|cancell?ed|all set)\b", re.I)

State = Literal["talking", "away", "handed_over", "ended"]


class Call:
    def __init__(self, *, call_id: str, caller: str, clinic: Clinic, emr: Emr, model: ChatModel, phone: Phone, store: Store,
                 handoffs: Handoffs, clock: Callable[[], datetime], safety_net: bool = True, filler_after: float = FILLER_AFTER):
        self.id, self.caller, self.clinic, self.model, self.phone = call_id, caller, clinic, model, phone
        self.store, self.handoffs, self.clock = store, handoffs, clock
        self.safety_net, self.filler_after = safety_net, filler_after
        self.desk = Desk(clinic, emr, store, call_id, clock)
        self.tools = tool_specs(clinic)
        self.state: State = "talking"
        self.messages: list[dict[str, Any]] = []
        self.system = ""
        self._just_said: list[str] = []
        self._owed = ""  # what the caller must hear next, if the model has nothing to say
        self._waiting_tool: str | None = None  # the transfer tool call to answer when the carrier comes back
        self._lock = asyncio.Lock()

    # What the phone line tells us

    async def start(self) -> None:
        self.system = system_prompt(self.clinic, self.clock())
        self.store.start_call(self.id, self.clinic.id, self.caller, self.clock())
        self.messages.append({"role": "assistant", "content": self.clinic.greeting})
        self.store.add_turn(self.id, "agent", self.clinic.greeting, self.clock())
        log.info("call %s: started at %s", self.id, self.clinic.id)

    async def hear(self, text: str) -> None:
        """The caller finished saying something."""
        async with self._lock:
            if self.state != "talking" or not text.strip():
                return
            self.desk.turn += 1
            self.desk.heard, self._just_said = " ".join(self._just_said), []
            self._owed = ""
            self.messages.append({"role": "user", "content": text})
            self.store.add_turn(self.id, "caller", text, self.clock())
            await self._answer(red_flag(text) if self.safety_net else None)

    def interrupted(self, heard: str) -> None:
        """The caller talked over us. Keep only what they heard, so nothing assumes the rest was said."""
        self._just_said = [heard]
        for message in reversed(self.messages):
            if message["role"] == "assistant" and message.get("content"):
                if heard.strip() and heard.strip() in message["content"] and not message.get("tool_calls"):
                    message["content"] = f"{heard.strip()} [the caller interrupted here]"
                return

    async def nobody_answered(self, handoff: Handoff) -> None:
        """The carrier tried every number and gave the caller back to us."""
        async with self._lock:
            if self.state != "away":
                return
            self.state = "talking"
            await self._after_no_answer(handoff, self._waiting_tool)
            await self._answer(None)

    def taken_over(self) -> None:
        """Staff took the call through the carrier."""
        self.state = "handed_over"
        self.store.end_call(self.id, "handed over", self.clock())

    def lost_line(self) -> Handoff:
        """The speech session broke while the caller was still there. Open a handoff so staff can be rung."""
        self.state, lines = "away", self._caller_lines()
        return self.handoffs.open(call_id=self.id, reason="cannot_help", summary="The phone agent lost its connection during this call.",
                                  quote=lines[-1] if lines else "", decided_by="system", patient="", caller=self.caller)

    def hung_up(self) -> None:
        if self.state in ("talking", "away"):
            self.state = "ended"
        self.store.end_call(self.id, "caller hung up", self.clock())

    # The conversation

    async def _say(self, text: str) -> None:
        if text:
            self._just_said.append(text)
            self.store.add_turn(self.id, "agent", text, self.clock())
            await self.phone.say(text)

    async def _answer(self, flag: RedFlag | None) -> None:
        corrected = 0
        for _ in range(MAX_STEPS):
            try:
                reply = await self.model.reply([{"role": "system", "content": self.system}, *self.messages], self.tools)
            except ModelError as exc:
                log.error("call %s: model failed: %s", self.id, exc)
                callback = self.store.callback_for(self.id)
                if callback and not flag:  # staff have been rung already; don't keep the caller going round
                    await self._finish(f"I'm sorry, I'm still having trouble. We have your number, and someone will call you back {callback.promised}. Goodbye.")
                    return
                await self._take_over("cannot_help", "The phone agent stopped working during this call.", "system", flag)
                return
            self.messages.append(dict(reply.message))
            if not reply.tool_calls:
                if flag and not self._had_emergency():
                    self.messages.pop()  # never spoken
                    log.warning("call %s: safety net transfer (%s)", self.id, flag.label)
                    await self._take_over("emergency_symptoms", f"The caller mentioned {flag.label}.", "safety_net", flag)
                    return
                if self.desk.unconfirmed:
                    self.messages.pop()
                    await self._take_over("scheduling_problem", self._unconfirmed_summary(), "system", None)
                    return
                if untrue := self._untrue(reply.text):
                    self.messages.pop()  # never spoken
                    corrected += 1
                    log.warning("call %s: held back a reply: %s", self.id, untrue["problem"])
                    if corrected > 1 and self.desk.waiting:
                        await self._take_over("scheduling_problem", "The phone agent could not finish a change to the schedule. Nothing was saved.",
                                              "system", None)
                        return
                    if corrected == 1:
                        self._note(untrue)
                        continue
                text = reply.text or self._owed or "Sorry, I missed that. Could you say it again?"
                self.messages[-1]["content"] = text
                await self._say(text)
                return
            if await self._run_tools(reply.tool_calls, reply.text, flag):
                return
        await self._take_over("cannot_help", "The phone agent could not finish what the caller asked for.", "system", flag)

    def _untrue(self, text: str) -> dict[str, str] | None:
        """A reply that says something happened when it didn't: a person being rung, or a change being saved."""
        text = text.replace("\u2019", "'")
        if PROMISE.search(text):
            return {"problem": "nobody was rung", "next": "call transfer_to_person now, or answer without promising a person"}
        # Either the tool said "not yet", or a time was just read back and no tool was called at all.
        skipped = times_in(self.desk.heard) and not self.store.changes(self.id)
        if (self.desk.waiting or skipped) and CLAIM.search(text):
            return {"problem": f"nothing has been {self.desk.waiting or 'booked, moved or cancelled'} on this call",
                    "next": "if the caller said yes to it, call the tool; if not, ask them"}
        return None

    async def _run_tools(self, calls: list[dict[str, Any]], text: str, flag: RedFlag | None) -> bool:
        """Run what the model asked for. True when the turn is over."""
        parsed = []
        for c in calls:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = None
            parsed.append((c["id"], c["function"]["name"], args if isinstance(args, dict) else None))

        transfer = next((p for p in parsed if p[1] == "transfer_to_person"), None)
        if transfer:
            # Getting a person comes first; anything else asked for in the same breath is dropped.
            for cid, name, _ in parsed:
                if cid != transfer[0]:
                    self._result(cid, {"skipped": f"{name} was not run because the call is being transferred"})
            return await self._transfer(transfer[0], transfer[2] or {}, flag)

        untrue = self._untrue(text)
        if untrue:
            log.warning("call %s: held back a reply: %s", self.id, untrue["problem"])
            text = self.messages[-1]["content"] = ""
        ending = any(name == "end_call" for _, name, _ in parsed) and not untrue
        if text:
            await self._say(text)
        for cid, name, args in parsed:
            if args is None:
                self._result(cid, {"error": "the arguments were not valid JSON"})
            elif name == "end_call":
                self._result(cid, untrue or {"status": "ended"})
            elif name == "save_callback_details":
                self._result(cid, self._save_callback(args))
            else:
                self._result(cid, await self._with_filler(self.desk.run(name, args), quiet=bool(text)))
        if ending and not self.desk.unconfirmed and not flag:
            await self._finish("" if text else "Thank you for calling. Goodbye.")
            return True
        return False

    async def _finish(self, goodbye: str) -> None:
        await self._say(goodbye)
        self.state = "ended"
        self.store.end_call(self.id, "finished", self.clock())
        await self.phone.hang_up()

    async def _with_filler(self, work, *, quiet: bool) -> dict[str, Any]:
        task = asyncio.ensure_future(work)
        done, _ = await asyncio.wait({task}, timeout=self.filler_after)
        if not done and not quiet:
            await self._say("One moment while I check the schedule.")
        return await task

    def _result(self, tool_call_id: str, content: dict[str, Any]) -> None:
        self.messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": json.dumps(content)})

    def _note(self, content: dict[str, Any]) -> None:
        self.messages.append({"role": "user", "content": f"[note from the phone system, not the caller] {json.dumps(content)}"})

    # Getting a person

    def _caller_lines(self) -> list[str]:
        return [text for who, text in self.store.transcript(self.id) if who == "caller"]

    def _had_emergency(self) -> bool:
        return any(h.urgency == "emergency" for h in self.store.handoffs(call_id=self.id))

    def _unconfirmed_summary(self) -> str:
        what = {"book_appointment": "a new booking", "move_appointment": "moving an appointment",
                "cancel_appointment": "cancelling an appointment"}[self.desk.unconfirmed]
        return f"The system did not confirm {what}. Please check the schedule before changing anything."

    async def _transfer(self, tool_call_id: str, raw: dict[str, Any], flag: RedFlag | None) -> bool:
        try:
            args = Transfer.model_validate(raw)
        except ValidationError as exc:
            if not flag:
                self._result(tool_call_id, {"error": "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors())})
                return False
            args = Transfer(reason="emergency_symptoms", summary=f"The caller mentioned {flag.label}.")
        reason = "emergency_symptoms" if flag and not self._had_emergency() else args.reason
        if reason != "emergency_symptoms" and len(self.store.handoffs(call_id=self.id)) >= MAX_HANDOFFS:
            self._result(tool_call_id, {"status": "already tried", "next": "nobody is free; the saved callback stands"})
            return False
        quote = args.quote if said_by_caller(args.quote, self._caller_lines()) else ""
        summary = args.summary if not self.desk.unconfirmed else f"{args.summary} {self._unconfirmed_summary()}"
        return await self._ring(reason, summary, quote, "model", flag, tool_call_id)

    async def _take_over(self, reason: str, summary: str, decided_by: str, flag: RedFlag | None) -> None:
        """Code, not the model, decided this call needs a person."""
        lines = self._caller_lines()
        if decided_by == "system" and flag:
            reason = "emergency_symptoms"
        if decided_by == "system" and not flag:
            await self._say("I'm sorry, I'm having trouble with that.")
        if await self._ring(reason, summary, lines[-1] if lines else "", decided_by, flag, None):
            return
        self.messages.append({"role": "assistant", "content": self._owed})
        await self._say(self._owed)

    async def _ring(self, reason: str, summary: str, quote: str, decided_by: str, flag: RedFlag | None, tool_call_id: str | None) -> bool:
        """Open a handoff and ring people. True when this turn is over, False when the model should speak next."""
        p = self.desk.patient
        handoff = self.handoffs.open(call_id=self.id, reason=reason, summary=summary, quote=quote, decided_by=decided_by,
                                     patient=f"{p.first_name} {p.last_name}, identity checked" if p else "", caller=self.caller)
        self.desk.unconfirmed = ""
        log.info("call %s: handoff %s, %s, decided by %s", self.id, handoff.id, reason, decided_by)
        await self._say(self.handoffs.to_caller(handoff, self_harm=mentions_self_harm(f"{summary} {quote}") or bool(flag and flag.self_harm)))
        outcome = await self.phone.ring_staff(handoff)
        if outcome == "connected":
            self.state = "handed_over"
            self.store.end_call(self.id, "handed over", self.clock())
            return True
        if outcome == "elsewhere":
            self.state, self._waiting_tool = "away", tool_call_id
            return True
        await self._after_no_answer(handoff, tool_call_id)
        return False

    async def _after_no_answer(self, handoff: Handoff, tool_call_id: str | None) -> None:
        callback = self.handoffs.give_up(handoff)
        log.info("call %s: nobody answered handoff %s, callback %s saved", self.id, handoff.id, callback.id)
        if handoff.urgency == "emergency":
            await self._say("I couldn't reach anyone just now. Please don't wait for us: hang up and dial 911 if this is an emergency.")
        self._owed = (f"Nobody could pick up, so I've asked our team to call you back {callback.promised}. "
                      "If you'd like a different number or time, tell me now.")
        note = {"status": "nobody picked up", "callback": "saved", "promised": callback.promised, "number": handoff.caller,
                "next": "tell the caller a person will call back and when; ask if this number is best and what time suits, then save_callback_details"}
        if handoff.urgency == "emergency":
            note["already_said"] = "the caller has been told to hang up and dial 911"
        if tool_call_id:
            self._result(tool_call_id, note)
        else:
            self._note(note)

    def _save_callback(self, raw: dict[str, Any]) -> dict[str, Any]:
        try:
            a = CallbackDetails.model_validate(raw)
        except ValidationError as exc:
            return {"error": "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors())}
        callback = self.store.callback_for(self.id)
        if not callback:
            return {"error": "there is no callback on this call; use transfer_to_person if they need a person"}
        about = callback.about if a.about in callback.about else f"{callback.about} Caller adds: {a.about}"
        self.store.update_callback(callback.id, phone=a.phone, best_time=a.best_time, about=about)
        return {"status": "saved", "promised": callback.promised}
