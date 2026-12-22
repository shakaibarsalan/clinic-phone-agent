"""Getting a person on the line, and what happens when nobody picks up.

A handoff is a small state machine kept in the store, so the same steps work
whether the phone is simulated (one process, one loop) or Twilio (a separate
webhook request per step):

    open -> ring a number -> accepted            -> connected
                          -> anything else       -> ring the next number
                          -> no numbers left     -> unanswered, callback saved

The person who picks up hears the summary first and has to accept. A call that
is answered but not accepted (voicemail, a child, a pocket) counts as no answer.
The summary is only read out after a keypress, so it is never left on a voicemail.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta

from .config import REASON_LABELS, Clinic, StaffLine, urgency_of
from .store import Callback, Handoff, Store

ACCEPTED = "accepted"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("\u2019", "'"))


def said_by_caller(quote: str, caller_lines: list[str]) -> bool:
    """True if the quote really is something the caller said, ignoring case and punctuation."""
    q = " ".join(_words(quote))
    return bool(q) and any(q in " ".join(_words(line)) for line in caller_lines)


class Handoffs:
    def __init__(self, clinic: Clinic, store: Store, clock: Callable[[], datetime]):
        self.clinic, self.store, self.clock = clinic, store, clock

    def open(self, *, call_id: str, reason: str, summary: str, quote: str, decided_by: str, patient: str, caller: str) -> Handoff:
        return self.store.add_handoff(
            call_id=call_id, clinic=self.clinic.id, reason=reason, urgency=urgency_of(reason), summary=summary, quote=quote,
            decided_by=decided_by, patient=patient, caller=caller, created=self.clock().isoformat())

    def _plan(self, handoff: Handoff) -> list[tuple[StaffLine, str]]:
        opened = datetime.fromisoformat(handoff.created)  # the plan must not change if the clinic closes mid-ring
        return [(line, n) for line in self.clinic.lines_for(handoff.reason, opened) for n in line.numbers]

    def next_number(self, handoff: Handoff) -> tuple[StaffLine, str] | None:
        plan, tried = self._plan(handoff), len(self.store.attempts(handoff.id))
        return plan[tried] if tried < len(plan) else None

    def result(self, handoff: Handoff, number: str, result: str) -> bool:
        """Note how ringing this number went. True if the person took the call."""
        label = next((line.label for line, n in self._plan(handoff) if n == number), "")
        self.store.add_attempt(handoff.id, label, number, result, self.clock())
        if result == ACCEPTED:
            self.store.close_handoff(handoff.id, "connected", label)
            return True
        return False

    def give_up(self, handoff: Handoff) -> Callback:
        """Nobody answered. Save the callback at once, before asking the caller anything, in case they hang up."""
        self.store.close_handoff(handoff.id, "unanswered")
        if earlier := self.store.callback_for(handoff.call_id):
            urgency = max(earlier.urgency, handoff.urgency, key=["routine", "urgent", "emergency"].index)
            about = earlier.about if handoff.summary in earlier.about else f"{earlier.about} Then: {handoff.summary}"
            self.store.widen_callback(earlier.id, handoff_id=handoff.id, about=about, urgency=urgency,
                                      promised=earlier.promised if urgency == earlier.urgency else self.promise(urgency))
            callback = self.store.callback_for(handoff.call_id)
            assert callback
            return callback
        return self.store.add_callback(
            call_id=handoff.call_id, clinic=self.clinic.id, handoff_id=handoff.id, phone=handoff.caller, about=handoff.summary,
            urgency=handoff.urgency, best_time="", promised=self.promise(handoff.urgency), created=self.clock().isoformat())

    def promise(self, urgency: str) -> str:
        if urgency == "routine":
            return self.clinic.callback.routine
        by = (self.clock() + timedelta(minutes=self.clinic.callback.urgent_minutes)).astimezone(self.clinic.tz)
        return f"within {self.clinic.callback.urgent_minutes} minutes, by {by.hour % 12 or 12}:{by:%M %p}"

    # What people hear

    def to_caller(self, handoff: Handoff, *, self_harm: bool = False) -> str:
        """Said before anyone is rung. Fixed text: what to do in an emergency is not left to the model."""
        if handoff.urgency == "emergency" or self_harm:
            crisis = " You can also call or text 988 at any time to reach someone right away." if self_harm else ""
            return ("If this is an emergency, hang up and dial 911 now." + crisis + " Stay on the line and I'll get someone from our team.")
        # Models sometimes file an emergency as merely urgent, so urgent callers hear about 911 too.
        worse = "If it gets worse, don't wait for us: hang up and dial 911." if handoff.urgency == "urgent" else ""
        hold = "I'll get someone on the line for you. Please hold." if self._plan(handoff) else ""
        return f"{hold} {worse}".strip()

    def opening(self, handoff: Handoff) -> str:
        """The first thing whoever answers hears. It may be a voicemail, so nothing about the caller is in it."""
        return f"{self.clinic.name} phone agent with a call for you. {REASON_LABELS[handoff.reason]}."

    def summary(self, handoff: Handoff) -> str:
        """What the staff member hears once they have pressed a key, before the caller is connected."""
        who = f"Caller: {handoff.patient}." if handoff.patient else "Caller not identified yet."
        quote = f' In their words: "{handoff.quote}"' if handoff.quote else ""
        return f"{who} {handoff.summary}{quote}"
