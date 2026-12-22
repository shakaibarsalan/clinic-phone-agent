"""Twilio Voice: ConversationRelay for the conversation, <Dial> for reaching staff.

ConversationRelay does the speech both ways and talks to us over a websocket in
text. To ring staff, the websocket session ends with the handoff id; Twilio then
asks /twilio/after-agent what to do and we answer with <Dial>, one staff number
per request. The person who picks up presses 1 to hear the summary and 1 again to
take the call. That keypress, not Twilio's call status, is what counts as an
answer, so voicemail never takes a call and never records the summary. If nobody
takes it, the caller is reconnected to the agent.

Written against Twilio's documentation and tested with simulated requests.
It has not been run on a real phone number.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable, Mapping
from xml.sax.saxutils import escape, quoteattr

from ..store import Handoff


def signature(token: str, url: str, params: Mapping[str, str] | None = None) -> str:
    """X-Twilio-Signature for a request: the URL, then each POST field and value in name order."""
    text = url + "".join(k + v for k, v in sorted((params or {}).items()))
    return base64.b64encode(hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()).decode()


def signed(token: str, url: str, params: Mapping[str, str] | None, given: str | None) -> bool:
    return hmac.compare_digest(signature(token, url, params), given or "")


# TwiML

def _response(*verbs: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{"".join(verbs)}</Response>'


def connect_agent(*, socket_url: str, after_url: str, greeting: str = "", handoff_id: int | None = None) -> str:
    """Connect the caller to the agent. handoff_id means they are coming back after nobody picked up."""
    hello = f" welcomeGreeting={quoteattr(greeting)}" if greeting else ""
    back = f'<Parameter name="handoff" value="{handoff_id}"/>' if handoff_id else ""
    return _response(f'<Connect action={quoteattr(after_url)}><ConversationRelay url={quoteattr(socket_url)}{hello} interruptible="speech" '
                     f'dtmfDetection="true">{back}</ConversationRelay></Connect>')


def dial(*, number: str, seconds: int, caller_id: str, whisper_url: str, result_url: str) -> str:
    return _response(f'<Dial action={quoteattr(result_url)} timeout="{seconds}" answerOnBridge="true" callerId={quoteattr(caller_id)}>'
                     f"<Number url={quoteattr(whisper_url)}>{escape(number)}</Number></Dial>")


def ask_for_1(text: str, then: str, next_url: str) -> str:
    """Played to the staff member only. No keypress means no connection."""
    said = f"<Say>{escape(text)}</Say><Say>Press 1 to {escape(then)}.</Say>"
    return _response(f'<Gather numDigits="1" timeout="10" action={quoteattr(next_url)}>{said}</Gather>', "<Hangup/>")


def connected() -> str:
    """Empty TwiML in a <Number> url lets the two calls be joined."""
    return _response()


def hang_up(say: str = "") -> str:
    return _response(f"<Say>{escape(say)}</Say>" if say else "", "<Hangup/>")


class RelayPhone:
    """The Phone the call session talks to, over ConversationRelay's websocket."""

    def __init__(self, send: Callable[[str], Awaitable[None]]):
        self._send = send

    async def _message(self, **message) -> None:
        await self._send(json.dumps(message))

    async def say(self, text: str) -> None:
        await self._message(type="text", token=text, last=True)

    async def ring_staff(self, handoff: Handoff):
        await self._message(type="end", handoffData=json.dumps({"handoff": handoff.id}))
        return "elsewhere"

    async def hang_up(self) -> None:
        await self._message(type="end", handoffData=json.dumps({"finished": True}))
