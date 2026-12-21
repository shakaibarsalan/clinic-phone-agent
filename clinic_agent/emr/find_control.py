"""Find a control the portal has renamed.

Vendors change labels without warning. When the expected button or field isn't
on the page, the model gets the names of the controls that are there and picks
the one that does the same job, or none. It chooses from a list; it never
writes selectors or clicks by itself. The wrapper still reads every change back
afterwards, and never uses this for the button that cancels an appointment.
"""

from __future__ import annotations

import json
import logging

from ..llm.chat import ChatModel, ModelError

log = logging.getLogger(__name__)

PICK = {
    "type": "function",
    "function": {
        "name": "pick_control",
        "description": "Say which control on the page does the job.",
        "parameters": {
            "type": "object",
            "properties": {"number": {"type": "integer", "description": "The control's number, or 0 if none of them does this job."}},
            "required": ["number"],
        },
    },
}


class ControlFinder:
    def __init__(self, model: ChatModel):
        self.model = model

    async def pick(self, *, old_name: str, role: str, page_title: str, names: list[str]) -> str | None:
        if not names:
            return None
        listing = "\n".join(f"{i}. {n}" for i, n in enumerate(names, start=1))
        prompt = (f'A script works with a clinic scheduling website. On the page "{page_title}" it expected a {role} named '
                  f'"{old_name}", but the site has changed its labels. These are the {role}s on the page now:\n{listing}\n\n'
                  f"Which one does the same job? Answer 0 if you are not sure.")
        try:
            reply = await self.model.reply([{"role": "user", "content": prompt}], [PICK],
                                           tool_choice={"type": "function", "function": {"name": "pick_control"}}, max_tokens=400)
            number = int(json.loads(reply.tool_calls[0]["function"]["arguments"])["number"])
        except (ModelError, IndexError, KeyError, ValueError, TypeError):
            return None
        found = names[number - 1] if 1 <= number <= len(names) else None
        log.warning("portal control %r (%s) is gone; using %r instead", old_name, role, found)
        return found
