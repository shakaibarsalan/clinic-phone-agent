"""A model that says what the test tells it to."""

import itertools
import json

from clinic_agent.llm.chat import ModelError, Reply

_ids = itertools.count(1)


def says(text):
    return Reply({"role": "assistant", "content": text})


def uses(name, text="", **args):
    return Reply({"role": "assistant", "content": text, "tool_calls": [
        {"id": f"t{next(_ids)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})


def both(*replies):
    """Several tool calls in one reply."""
    return Reply({"role": "assistant", "content": "", "tool_calls": [c for r in replies for c in r.tool_calls]})


class ScriptedModel:
    name = "scripted"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    async def reply(self, messages, tools, *, tool_choice="auto", max_tokens=700):
        self.seen.append(json.loads(json.dumps(messages)))
        if not self.replies:
            raise AssertionError("the model was asked for more replies than the test wrote")
        nxt = self.replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def last_tool_result(self):
        return json.loads(next(m for m in reversed(self.seen[-1]) if m["role"] == "tool")["content"])


DOWN = ModelError("HTTP 503")
