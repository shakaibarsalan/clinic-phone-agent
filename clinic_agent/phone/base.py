"""What the agent needs from a phone line."""

from __future__ import annotations

from typing import Literal, Protocol

from ..store import Handoff

# "elsewhere": the carrier rings staff through its own webhooks and will call back into the session if nobody answers.
RingOutcome = Literal["connected", "unanswered", "elsewhere"]


class Phone(Protocol):
    async def say(self, text: str) -> None: ...

    async def ring_staff(self, handoff: Handoff) -> RingOutcome: ...

    async def hang_up(self) -> None: ...
