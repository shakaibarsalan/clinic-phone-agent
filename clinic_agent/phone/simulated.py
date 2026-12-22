"""A phone that exists only in memory: the default for the terminal, tests and the evaluation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..handoff import ACCEPTED, Handoffs
from ..store import Handoff

# How a staff number behaves when rung. "voicemail" answers but never accepts.
BEHAVIOURS = ("accepts", "declines", "voicemail", "busy", "no_answer")


class SimulatedPhone:
    def __init__(self, handoffs: Handoffs, staff: dict[str, str] | None = None, *, default: str = "accepts",
                 on_say: Callable[[str], Awaitable[None]] | None = None):
        self.handoffs = handoffs
        self.staff = staff or {}
        self.default = default
        self.on_say = on_say
        self.spoken: list[str] = []
        self.whispers: list[tuple[str, str]] = []  # number, what was played there before connecting
        self.connected_to: str | None = None
        self.hung_up = False

    async def say(self, text: str) -> None:
        self.spoken.append(text)
        if self.on_say:
            await self.on_say(text)

    async def ring_staff(self, handoff: Handoff):
        while target := self.handoffs.next_number(handoff):
            _, number = target
            behaviour = self.staff.get(number, self.default)
            if behaviour in ("accepts", "declines", "voicemail"):
                pressed_a_key = behaviour != "voicemail"
                self.whispers.append((number, self.handoffs.opening(handoff) + (f" {self.handoffs.summary(handoff)}" if pressed_a_key else "")))
            result = {"accepts": ACCEPTED, "declines": "declined", "voicemail": "not_accepted"}.get(behaviour, behaviour)
            if self.handoffs.result(handoff, number, result):
                self.connected_to = number
                return "connected"
        return "unanswered"

    async def hang_up(self) -> None:
        self.hung_up = True
