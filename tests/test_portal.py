"""What goes wrong with a web portal: slow pages, expired sessions, renamed controls, lost writes."""

import asyncio
import json
import time
from datetime import date

import pytest

from clinic_agent.emr.base import EmrUnavailable, WriteNotConfirmed
from clinic_agent.emr.find_control import ControlFinder
from clinic_agent.emr.portal import PortalEmr
from clinic_agent.llm.chat import ModelError, Reply

from .conftest import NOW, TZ
from .fakes import ScriptedModel

MARIA = ("Maria", "Lopez", date(1984, 3, 12))


def picks(*numbers):
    return ScriptedModel(*[Reply({"role": "assistant", "content": "", "tool_calls": [
        {"id": f"p{i}", "type": "function", "function": {"name": "pick_control", "arguments": json.dumps({"number": n})}}]})
        for i, n in enumerate(numbers)])


async def test_signs_in_again_when_the_session_expires(portal):
    assert await portal.find_patient(*MARIA)
    portal.server.state.sessions.clear()
    assert (await portal.find_patient(*MARIA)).id == "pat-lopez"


async def test_wrong_password_is_a_clear_failure(portal, browser):
    bad = PortalEmr(portal.url, username="demo", password="wrong", tz=TZ, timeout=6, browser=browser)
    with pytest.raises(EmrUnavailable, match="rejected our sign-in"):
        await bad.find_patient(*MARIA)
    await bad.aclose()


async def test_a_slow_portal_fails_within_its_time_budget(portal):
    await portal.warm_up()
    portal.timeout = 1.0
    portal.server.state.knobs["delay"] = 5
    began = time.monotonic()
    with pytest.raises(EmrUnavailable, match="timed out"):
        await portal.find_patient(*MARIA)
    assert time.monotonic() - began < 3


async def test_portal_down(portal):
    portal.server.state.knobs["down"] = True
    with pytest.raises(EmrUnavailable, match="HTTP 503"):
        await portal.find_patient(*MARIA)


async def test_a_change_the_portal_did_not_keep_is_reported_as_unknown(portal, week):
    """The portal shows a success page, but the patient's page doesn't have the change."""
    slot = (await portal.openings("follow_up", *week))[0]
    [appt] = await portal.appointments("pat-lopez", NOW)
    portal.server.state.knobs["lose_writes"] = True
    with pytest.raises(WriteNotConfirmed):
        await portal.book("pat-thompson", slot, "")
    with pytest.raises(WriteNotConfirmed):
        await portal.cancel(appt, "")


async def test_a_timeout_after_submitting_is_unknown_not_failed(portal, week):
    slot = (await portal.openings("follow_up", *week))[0]
    real_press = portal._press

    async def slow_press(op, name, **kw):
        await real_press(op, name, **kw)
        if kw.get("writes"):
            portal.server.state.knobs["delay"] = 5

    portal._press, portal.timeout = slow_press, 2.0
    with pytest.raises(WriteNotConfirmed, match="after submitting"):
        await portal.book("pat-thompson", slot, "")
    portal.server.state.knobs["delay"], portal.timeout = 0, 6
    assert len(await portal.appointments("pat-thompson", NOW)) == 1  # it had been saved: a retry would have booked twice


async def test_renamed_controls_are_found_once_and_remembered(portal):
    portal.server.state.knobs["relabelled"] = True
    portal.finder = ControlFinder(picks(1, 1))
    assert (await portal.find_patient(*MARIA)).id == "pat-lopez"
    asked = [m[0]["content"] for m in portal.finder.model.seen]
    assert len(asked) == 2 and "Birth date (MM/DD/YYYY)" in asked[0] and "Find patients" in asked[1]
    assert (await portal.find_patient(*MARIA)).id == "pat-lopez"
    assert len(portal.finder.model.seen) == 2


@pytest.mark.parametrize("finder", [None, ControlFinder(picks(0)), ControlFinder(picks(99)), ControlFinder(ScriptedModel(ModelError("HTTP 503")))],
                         ids=["no model", "not sure", "not on the list", "model down"])
async def test_an_unknown_control_stops_the_operation(portal, finder):
    portal.server.state.knobs["relabelled"] = True
    portal.finder = finder
    with pytest.raises(EmrUnavailable, match="no textbox named 'Date of birth'"):
        await portal.find_patient(*MARIA)


async def test_a_renamed_cancel_button_is_never_guessed(portal, monkeypatch):
    [appt] = await portal.appointments("pat-lopez", NOW)
    monkeypatch.setitem(__import__("demo.portal.app", fromlist=["RELABELLED"]).RELABELLED, "cancel", "Remove visit")
    portal.server.state.knobs["relabelled"] = True
    portal.finder = ControlFinder(picks())  # would fail the test if it were asked
    with pytest.raises(EmrUnavailable, match="no button named 'Cancel appointment'"):
        await portal.cancel(appt, "")
    assert len(await portal.appointments("pat-lopez", NOW)) == 1


async def test_starts_and_closes_its_own_browser(portal):
    own = PortalEmr(portal.url, username="demo", password="demo", tz=TZ, timeout=20)
    await own.warm_up()
    assert (await own.find_patient(*MARIA)).id == "pat-lopez"
    await own.aclose()


async def test_four_callers_at_once(portal):
    found = await asyncio.gather(*[portal.find_patient(*MARIA) for _ in range(4)])
    assert {p.id for p in found} == {"pat-lopez"}
