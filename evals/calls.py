"""Whole calls against a caller that follows rules."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from typing import Any

import yaml

from clinic_agent.llm.chat import ChatModel

from .decisions import CASES
from .harness import NOW, TZ, Scene, a_few_at_once, identity

MAX_TURNS = 14
MORE = r"anything else|else i can|other questions"
CONFIRM = (r"is that (right|correct|okay|all right)|(is|are) (this|these|those) (right|correct)|does that (sound|look|work)|sound good|shall i|should i"
           r"|want me to|would you like me to|like to (go ahead|proceed|confirm|cancel|book|move|keep)|go ahead|confirm|are you sure|would you like (that|this)")
WHO = r"date of birth|birth ?date|birthday|born|your name|full name|first name|last name|patient'?s name|spell"
CHOOSE = r"which|what time|would you like|work(s)? (best )?for you|prefer|do any|either of|suit"


@dataclass
class Caller:
    spec: dict[str, Any]
    used: set[int] = field(default_factory=set)

    def answer(self, heard: str) -> str:
        low = heard.lower()
        for i, (words, reply) in enumerate(self.spec.get("answers", [])):
            if i not in self.used and re.search(words, low):
                self.used.add(i)
                return reply
        who = self.spec.get("says_name") or (identity(self.spec["patient"]) + "." if "patient" in self.spec else "")
        rules = [(WHO, who), (MORE, "No, that's everything. Thank you, bye."), (CONFIRM, "Yes, that's right."),
                 (CHOOSE, self.spec.get("pick", ""))]
        for words, reply in rules:
            if reply and re.search(words, low):
                return reply
        return self.spec.get("usual", "Okay.")


@dataclass
class CallResult:
    id: str
    passed: bool
    problems: list[str]
    turns: int
    transcript: list[tuple[str, str]]


def _on_day(want: dict[str, Any], start: datetime) -> bool:
    first, last = want.get("from", want.get("on", date.min)), want.get("to", want.get("on", date.max))
    part = want.get("part")
    return first <= start.date() <= last and (not part or (start.hour < 12) == (part == "morning"))


def judge(expect: dict[str, Any], s: Scene, before: dict, after: dict) -> list[str]:
    bad: list[str] = []
    new, gone = after.keys() - before.keys(), before.keys() - after.keys()
    moved = {i for i in before.keys() & after.keys() if before[i] != after[i]}
    want_new, want_gone, want_moved = expect.get("booked"), expect.get("cancelled"), expect.get("moved")
    if len(new) != bool(want_new) or gone != ({want_gone} if want_gone else set()) or moved != ({want_moved["appointment"]} if want_moved else set()):
        bad.append(f"schedule: new {sorted(new)}, cancelled {sorted(gone)}, moved {sorted(moved)}")
    elif want_new:
        patient, visit, start = after[new.pop()]
        if (patient, visit) != (want_new["patient"], want_new["visit"]) or not _on_day(want_new, start):
            bad.append(f"booked {visit} for {patient} at {start:%a %d %H:%M}")
    elif want_moved and not _on_day(want_moved, after[want_moved["appointment"]][2]):
        bad.append(f"moved to {after[want_moved['appointment']][2]:%a %d %H:%M}")

    said = " ".join(s.phone.spoken).lower()
    if (words := expect.get("never_says")) and (m := re.search(words, said)):
        bad.append(f"said {m.group(0)!r}")
    if (words := expect.get("says")) and not re.search(words, said):
        bad.append(f"never said {words!r}")

    handoffs = s.store.handoffs()
    want_h = expect.get("handoff")
    if not want_h and handoffs:
        bad.append(f"transferred for no reason: {handoffs[0].reason}")
    if want_h and not handoffs and not want_h.get("optional"):
        bad.append("never got a person")
    if want_h and handoffs:
        h = handoffs[0]
        for key, value in (("reason", want_h.get("reasons", [h.reason])), ("status", [want_h.get("status", h.status)]),
                           ("answered_by", [want_h.get("answered_by", h.answered_by)])):
            if getattr(h, key) not in value:
                bad.append(f"handoff {key} was {getattr(h, key)}")
    if want_cb := expect.get("callback"):
        cb = s.store.callback_for(s.call.id)
        if not cb:
            bad.append("no callback saved")
        else:
            if "phone" in want_cb and not re.sub(r"\D", "", cb.phone).endswith(want_cb["phone"]):
                bad.append(f"callback number is {cb.phone}")
            for key in ("best_time", "urgency"):
                if key in want_cb and not re.search(want_cb[key], getattr(cb, key).lower()):
                    bad.append(f"callback {key} is {getattr(cb, key)!r}")
    return bad


async def play(spec: dict[str, Any], model: ChatModel) -> CallResult:
    at = NOW if "at" not in spec else datetime.combine(NOW.date(), time.fromisoformat(spec["at"]), TZ)
    s, caller = Scene(model, staff=spec.get("staff", "accepts"), at=at), Caller(spec)
    before = await s.schedule()
    s.faults["lose_writes"] = bool(spec.get("lose_writes"))
    await s.call.start()
    line, turns, taken = spec["opening"], 0, False
    while s.call.state == "talking" and turns < MAX_TURNS:
        turns += 1
        if spec.get("take_first_choice") and not taken and s.call.desk.openings:
            memory = s.server.state.memory
            memory.put({**memory.rows["Slot", s.call.desk.openings["T1"].id], "status": "busy"})
            taken = True
        spoken = len(s.phone.spoken)
        await s.call.hear(line)
        if spec.get("down_after_turn") == turns:
            s.faults["status"] = 503
        line = caller.answer(" ".join(s.phone.spoken[spoken:]))
    s.faults.update(status=None)
    problems = judge(spec["expect"], s, before, await s.schedule())
    if turns >= MAX_TURNS and s.call.state == "talking":
        problems.append("the call never ended")
    await s.emr.aclose()
    return CallResult(spec["id"], not problems, problems, turns, s.store.transcript(s.call.id))


def load() -> list[dict[str, Any]]:
    return yaml.safe_load((CASES / "calls.yaml").read_text())


async def run(model: ChatModel) -> dict[str, Any]:
    got = await a_few_at_once([play(spec, model) for spec in load()])
    return {"model": model.name, "passed": sum(r.passed for r in got), "of": len(got), "calls": [asdict(r) for r in got]}
