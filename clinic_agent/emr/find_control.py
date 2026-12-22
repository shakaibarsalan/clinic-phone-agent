"""Find a control the portal has renamed.

Vendors change labels without warning. When the expected button or field isn't
on the page, the model gets the names of the controls that are there and picks
the one that does the same job, or none. It chooses from a list; it never
writes selectors or clicks by itself. The wrapper still reads every change back
afterwards, and never uses this for the button that cancels an appointment.
"""

from __future__ import annotations

import logging
import re

from ..llm.chat import ChatModel, ModelError

log = logging.getLogger(__name__)

class ControlFinder:
    def __init__(self, model: ChatModel):
        self.model = model

    async def pick(self, *, old_name: str, role: str, page_title: str, names: list[str]) -> str | None:
        if not names:
            return None
        listing = "\n".join(f"{i}. {n}" for i, n in enumerate(names, start=1))
        prompt = (f'A script works with a clinic scheduling website. On the page "{page_title}" it expected a {role} named '
                  f'"{old_name}", but the site has changed its labels. These are the {role}s on the page now:\n{listing}\n\n'
                  f"Which one does the same job? Reply with its number only, or 0 if none of them does or you are not sure.")
        try:
            reply = await self.model.reply([{"role": "user", "content": prompt}], [], max_tokens=400)
        except ModelError as exc:
            log.error("could not ask the model about portal control %r: %s", old_name, exc)
            return None
        number = int(reply.text.rstrip(".")) if re.fullmatch(r"\d{1,3}", reply.text.rstrip(".")) else 0
        found = names[number - 1] if 1 <= number <= len(names) else None
        log.warning("portal control %r (%s) is gone; using %r instead", old_name, role, found)
        return found
