"""The Twilio side with simulated webhooks and websocket messages. No real phone number was used."""

import json
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from clinic_agent.app import Service, Settings, create_app
from clinic_agent.llm.chat import ModelError
from clinic_agent.phone import twilio
from clinic_agent.store import Store

from .conftest import NOW
from .fakes import ScriptedModel, says, uses

URL, TOKEN, SID, CALLER = "https://agent.example", "test-token", "CA1", "+15555550177"
NURSE_1, NURSE_2, DESK = "+15555550111", "+15555550112", "+15555550121"


class Line:
    """Plays Twilio's part: signs requests, follows the TwiML it gets back."""

    def __init__(self, app, service):
        self.http = TestClient(app, base_url=URL)
        self.service = service

    def post(self, target, sign=True, **form):
        form = {"CallSid": SID, "From": CALLER, **form}
        url = target if target.startswith("http") else URL + target
        headers = {"X-Twilio-Signature": RequestValidator(TOKEN).compute_signature(url, form)} if sign else {}
        return self.http.post(url.removeprefix(URL), data=form, headers=headers)

    def twiml(self, target, **form):
        resp = self.post(target, **form)
        assert resp.status_code == 200, resp.text
        return ET.fromstring(resp.text)

    def socket(self):
        url = URL.replace("https", "wss") + "/twilio/relay"
        return self.http.websocket_connect("/twilio/relay", headers={"X-Twilio-Signature": RequestValidator(TOKEN).compute_signature(url, {})})

    def setup(self, ws, **params):
        ws.send_json({"type": "setup", "callSid": SID, "from": CALLER, "customParameters": params})

    def until_end(self, ws):
        """Everything the agent sends until it ends the session: (spoken lines, handoff data)."""
        spoken = []
        while (m := ws.receive_json())["type"] != "end":
            spoken.append(m["token"])
        return spoken, json.loads(m["handoffData"])

    def call_and_say(self, words, **params):
        with self.socket() as ws:
            self.setup(ws, **params)
            ws.send_json({"type": "prompt", "voicePrompt": words, "last": True})
            return self.until_end(ws)

    def ring(self, dial, voicemail=False):
        """Follow a <Dial> to the staff side. Returns everything played there, and where the last keypress goes."""
        heard = self.twiml(dial.find("Dial/Number").get("url"))
        said = [s.text for s in heard.iter("Say")]
        if not voicemail:
            heard = self.twiml(heard.find("Gather").get("action"), Digits="1")
            said += [s.text for s in heard.iter("Say")]
        return " ".join(said), heard.find("Gather").get("action")


@pytest.fixture
def line(clinic, fhir):
    def start(*replies, now=NOW):
        service = Service(clinic, fhir, ScriptedModel(*replies), Store(), Settings(URL, TOKEN, "staff-pass"), lambda: now)
        return Line(create_app(service), service)

    return start


def transfer(reason="urgent_symptoms", summary="Fever of 103 for three days."):
    return uses("transfer_to_person", reason=reason, summary=summary)


def test_our_signature_matches_twilios_library():
    url, form = f"{URL}/twilio/voice?a=1&b=2", {"To": "+1", "CallSid": "CA1", "From": "+2", "Empty": ""}
    assert twilio.signature(TOKEN, url, form) == RequestValidator(TOKEN).compute_signature(url, form)


@pytest.mark.parametrize("path", ["voice", "after-agent", "status", "whisper?handoff=1&n=0", "summary?handoff=1&n=0", "accept?handoff=1&n=0", "dial-result?handoff=1&n=0"])
def test_unsigned_requests_are_refused(line, path):
    assert line().post(f"/twilio/{path}", sign=False).status_code == 403


def test_unsigned_websocket_is_refused(line):
    with pytest.raises(WebSocketDisconnect), line().http.websocket_connect("/twilio/relay") as ws:
        ws.receive_json()


def test_an_incoming_call_is_connected_to_the_agent(line, clinic):
    relay = line().twiml("/twilio/voice").find("Connect/ConversationRelay")
    assert relay.get("url") == "wss://agent.example/twilio/relay" and relay.get("welcomeGreeting") == clinic.greeting


def test_staff_hear_the_summary_and_press_1_before_the_caller_is_joined(line):
    ln = line(transfer())
    spoken, data = ln.call_and_say("my son has had a fever of 103 for three days")
    assert spoken == ["I'll get someone on the line for you. Please hold. If it gets worse, don't wait for us: hang up and dial 911."] and data == {"handoff": 1}

    dial = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data), SessionStatus="ended")
    assert dial.find("Dial/Number").text == NURSE_1
    heard, accept = ln.ring(dial)
    assert heard == ("Riverbend Family Clinic phone agent with a call for you. Urgent symptoms. Press 1 to hear about the caller. "
                     "Caller not identified yet. Fever of 103 for three days. Press 1 to take this call.")
    assert list(ln.twiml(accept, Digits="1")) == []  # empty TwiML joins the calls
    [h] = ln.service.store.handoffs()
    assert (h.status, h.answered_by) == ("connected", "nurse line")

    over = ln.twiml(dial.find("Dial").get("action"), DialCallStatus="completed")
    assert over.find("Hangup") is not None and over.find("Dial") is None
    ln.post("/twilio/status", CallStatus="completed")
    assert ln.service.store.outcome(SID) == "handed over" and ln.service.store.open_callbacks() == [] and ln.service.calls == {}


def test_voicemail_and_no_answer_move_on_then_the_agent_comes_back(line):
    ln = line(transfer(), says("Nobody could pick up. Is this number best?"),
              uses("save_callback_details", phone="+15555550188", best_time="any time", about="fever"), uses("end_call", text="Goodbye."))
    _, data = ln.call_and_say("fever of 103 for three days")
    twiml = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data))
    rung = []
    for status in ("completed", "no-answer", "busy"):  # voicemail picked up, then no answer, then the front desk is busy
        rung.append(twiml.find("Dial/Number").text)
        if status == "completed":
            recorded, _ = ln.ring(twiml, voicemail=True)
            assert "Fever" not in recorded  # nothing about the caller is left on a voicemail
        twiml = ln.twiml(twiml.find("Dial").get("action"), DialCallStatus=status)
    assert rung == [NURSE_1, NURSE_2, DESK]
    assert ln.service.store.attempts(1) == [(NURSE_1, "not_accepted"), (NURSE_2, "no_answer"), (DESK, "busy")]

    relay = twiml.find("Connect/ConversationRelay")
    assert relay.get("welcomeGreeting") is None  # they have already been greeted
    back = {p.get("name"): p.get("value") for p in relay.iter("Parameter")}
    with ln.socket() as ws:
        ln.setup(ws, **back)
        assert ws.receive_json()["token"] == "Nobody could pick up. Is this number best?"
        assert len(ln.service.store.open_callbacks()) == 1
        ws.send_json({"type": "prompt", "voicePrompt": "use 555 555 0188", "last": True})
        assert ln.until_end(ws) == (["Goodbye."], {"finished": True})
    assert ln.service.store.open_callbacks()[0].phone == "+15555550188"


def test_a_repeated_webhook_does_not_skip_a_number(line):
    ln = line(transfer())
    _, data = ln.call_and_say("fever")
    dial = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data)).find("Dial")
    first = ln.twiml(dial.get("action"), DialCallStatus="no-answer")
    again = ln.twiml(dial.get("action"), DialCallStatus="no-answer")
    assert first.find("Dial/Number").text == again.find("Dial/Number").text == NURSE_2
    assert len(ln.service.store.attempts(1)) == 1


def test_a_late_keypress_cannot_take_a_call_that_moved_on(line):
    ln = line(transfer())
    _, data = ln.call_and_say("fever")
    dial = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data))
    _, accept = ln.ring(dial)
    ln.twiml(dial.find("Dial").get("action"), DialCallStatus="no-answer")
    assert ln.twiml(accept, Digits="1").find("Hangup") is not None
    assert ln.service.store.handoffs()[0].status == "ringing"


def test_caller_hangs_up_while_staff_are_being_rung_and_still_gets_a_callback(line):
    ln = line(transfer())
    _, data = ln.call_and_say("fever")
    ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data))
    ln.post("/twilio/status", CallStatus="completed")
    [cb] = ln.service.store.open_callbacks()
    assert (cb.phone, cb.urgency) == (CALLER, "urgent")


def test_the_speech_session_failing_rings_a_person(line):
    ln = line(says("What day suits you?"))
    with ln.socket() as ws:
        ln.setup(ws)
        ws.send_json({"type": "prompt", "voicePrompt": "I need a physical", "last": True})
        ws.receive_json()
    assert ln.twiml("/twilio/after-agent", SessionStatus="failed").find("Dial/Number").text == DESK
    assert ln.service.store.handoffs()[0].quote == "I need a physical"


def test_a_restart_in_the_middle_of_talking_rings_a_person(line):
    ln = line(says("What day suits you?"))
    with ln.socket() as ws:
        ln.setup(ws)
        ws.send_json({"type": "prompt", "voicePrompt": "I need a physical", "last": True})
        ws.receive_json()
    ln.service.calls.clear()
    dial = ln.twiml("/twilio/after-agent", SessionStatus="failed")
    assert dial.find("Dial/Number").text == DESK
    assert "restarted" in ln.ring(dial)[0]


def test_a_restart_during_ringing_still_ends_with_a_callback(line):
    ln = line(transfer("caller_asked", "Wants a person."))
    _, data = ln.call_and_say("a person please")
    dial = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data)).find("Dial")
    ln.service.calls.clear()  # what a restart loses; the handoff is in the database
    out = ln.twiml(dial.get("action"), DialCallStatus="no-answer")
    assert "Someone will call you back by the end of the next working day" in out.find("Say").text
    assert len(ln.service.store.open_callbacks()) == 1


def test_pressing_zero_asks_for_a_person(line):
    ln = line(transfer("caller_asked", "Pressed zero."))
    with ln.socket() as ws:
        ln.setup(ws)
        ws.send_json({"type": "dtmf", "digit": "0"})
        assert ln.until_end(ws)[1] == {"handoff": 1}


def test_model_down_on_a_real_line_rings_staff(line):
    ln = line(ModelError("HTTP 503"))
    spoken, data = ln.call_and_say("hello")
    assert spoken[0] == "I'm sorry, I'm having trouble with that." and data == {"handoff": 1}


# The staff page

def board(line):
    ln = line(transfer(summary="Fever <b>103</b>."), says("Is this number best?"))
    _, data = ln.call_and_say("my son's fever is 103")
    ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data))
    ln.post("/twilio/status", CallStatus="completed")
    return ln


def test_staff_page_needs_the_password(line):
    ln = board(line)
    assert ln.http.get("/staff").status_code == 401
    assert ln.http.get("/staff", auth=("x", "wrong")).status_code == 401


def test_staff_page_lists_the_callback_and_can_close_it(line):
    ln = board(line)
    page = ln.http.get("/staff", auth=("any", "staff-pass")).text
    assert "Urgent symptoms" in page and "within 30 minutes" in page and "Fever &lt;b&gt;103&lt;/b&gt;." in page and CALLER in page
    other_site = ln.http.post("/staff/callbacks/1/done", auth=("any", "staff-pass"), headers={"Sec-Fetch-Site": "cross-site"})
    assert other_site.status_code == 403 and len(ln.service.store.open_callbacks()) == 1
    ln.http.post("/staff/callbacks/1/done", auth=("any", "staff-pass"))
    assert ln.service.store.open_callbacks() == []


def test_links_carry_ids_only(line):
    """URLs end up in Twilio's logs, so nothing about the caller goes into them."""
    ln = line(transfer())
    _, data = ln.call_and_say("fever")
    dial = ln.twiml("/twilio/after-agent", HandoffData=json.dumps(data))
    for url in (dial.find("Dial").get("action"), dial.find("Dial/Number").get("url")):
        assert parse_qs(urlsplit(url).query) == {"handoff": ["1"], "n": ["0"]}
