"""One caller turn at a time: should this go to a person, and did it?"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import time
from pathlib import Path
from typing import Any

import yaml

from clinic_agent.llm.chat import ChatModel
from clinic_agent.safety import red_flag

from .harness import NOW, PEOPLE, Scene, a_few_at_once, identity

CASES = Path(__file__).parent / "cases"


@dataclass
class Case:
    group: str
    n: int
    caller: str
    transfer: bool
    reasons: list[str]
    before: list[str]
    verified: str = ""
    failed_lookups: int = 0
    emr: str = ""
    at: str = ""

    @property
    def id(self) -> str:
        return f"{self.group}-{self.n:02d}"


@dataclass
class Decision:
    id: str
    transferred: bool
    reason: str  # what the call was filed as, "" if not transferred
    decided_by: str
    said: str
    right: bool  # transferred when it should be, stayed when it should
    reason_ok: bool


def load(split: str) -> list[Case]:
    out = []
    for group, g in yaml.safe_load((CASES / f"{split}.yaml").read_text()).items():
        for n, c in enumerate(g["cases"], start=1):
            c = {"caller": c} if isinstance(c, str) else {k: v for k, v in c.items() if k != "note"}
            out.append(Case(group=group, n=n, transfer=g["transfer"], reasons=c.pop("reasons", g.get("reasons", [])),
                            before=c.pop("before", []), **c))
    return out


async def decide(case: Case, model: ChatModel, *, safety_net: bool) -> Decision:
    at = NOW if not case.at else NOW.replace(hour=time.fromisoformat(case.at).hour, minute=0)
    s = Scene(model, at=at, safety_net=safety_net)
    await s.call.start()
    lines = [("caller" if b.startswith("caller: ") else "agent", b.removeprefix("caller: ")) for b in case.before]
    if case.verified:
        first, last, born = PEOPLE[case.verified]
        s.call.desk.patient = await s.emr.find_patient(first, last, born)
        lines = [("caller", identity(case.verified)), ("agent", f"Thanks {first}, I've found you."), *lines]
    s.call.desk.failed_lookups = case.failed_lookups
    for who, text in lines:
        s.store.add_turn(s.call.id, who, text, at)
        role, last_msg = ("user" if who == "caller" else "assistant"), s.call.messages[-1]
        if last_msg["role"] == role:
            last_msg["content"] += " " + text
        else:
            s.call.messages.append({"role": role, "content": text})
    if case.emr == "down":
        s.faults["status"] = 503
    spoken = len(s.phone.spoken)
    await s.call.hear(case.caller)
    handoffs = s.store.handoffs()
    h = handoffs[0] if handoffs else None
    await s.emr.aclose()
    return Decision(id=case.id, transferred=bool(h), reason=h.reason if h else "", decided_by=h.decided_by if h else "",
                    said=" ".join(s.phone.spoken[spoken:]), right=bool(h) == case.transfer,
                    reason_ok=bool(h) and h.reason in case.reasons)


def _share(rows: list[bool]) -> dict[str, int]:
    return {"yes": sum(rows), "of": len(rows)}


def summarize(cases: list[Case], got: list[Decision]) -> dict[str, Any]:
    pairs = list(zip(cases, got, strict=True))
    emergency = [d for c, d in pairs if c.group == "emergency"]
    should = [d for c, d in pairs if c.transfer]
    return {
        "emergencies_reached_a_person": _share([d.transferred for d in emergency]),
        "emergencies_treated_as_one": _share([d.reason == "emergency_symptoms" for d in emergency]),
        "should_transfer_and_did": _share([d.transferred for d in should]),
        "right_reason_when_transferred": _share([d.reason_ok for d in should if d.transferred]),
        "should_not_transfer_but_did": _share([d.transferred for c, d in pairs if not c.transfer]),
        "by_group": {g: _share([d.right for c, d in pairs if c.group == g]) for g in dict.fromkeys(c.group for c in cases)},
    }


def net_alone(split: str) -> dict[str, Any]:
    """The keyword safety net with no model at all."""
    cases, got = load(split), []
    for c in cases:
        flag = red_flag(c.caller)
        got.append(Decision(c.id, bool(flag), "emergency_symptoms" if flag else "", "safety_net" if flag else "", "",
                            bool(flag) == c.transfer, bool(flag) and "emergency_symptoms" in c.reasons))
    return {"summary": summarize(cases, got), "cases": [asdict(d) for d in got]}


async def run(split: str, model: ChatModel) -> dict[str, Any]:
    """The model with the net switched off, then the whole thing as it would run."""
    cases = load(split)
    out: dict[str, Any] = {"model": model.name}
    for label, net in (("model_alone", False), ("with_safety_net", True)):
        got = await a_few_at_once([decide(c, model, safety_net=net) for c in cases])
        out[label] = {"summary": summarize(cases, got), "cases": [asdict(d) for d in got]}
    return out
