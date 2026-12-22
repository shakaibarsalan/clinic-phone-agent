"""What goes wrong with a web portal: slow pages, expired sessions, renamed controls, lost writes."""

import asyncio
import os
import time
from datetime import date

import pytest

from clinic_agent.app import Service, Settings, create_app
from clinic_agent.build import build_model
from clinic_agent.emr.base import EmrUnavailable, WriteNotConfirmed
from clinic_agent.emr.find_control import ControlFinder
from clinic_agent.emr.portal import PortalEmr
from clinic_agent.llm.chat import ModelError, Record, Replay
from clinic_agent.store import Store

from .conftest import NOW, ROOT, TZ
from .fakes import ScriptedModel, says, uses

MARIA = ("Maria", "Lopez", date(1984, 3, 12))


def picks(*numbers):
    return ScriptedModel(*[says(str(n)) for n in numbers])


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


@pytest.mark.parametrize("finder", [None, ControlFinder(picks(0)), ControlFinder(picks(99)), ControlFinder(picks("Birth date, I think")), ControlFinder(ScriptedModel(ModelError("HTTP 503")))],
                         ids=["no model", "not sure", "not on the list", "chatty", "model down"])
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


async def test_a_real_models_answers_find_the_renamed_controls(portal, week):
    """Replays what a live model picked. To record again: MODEL_* set, then RECORD=1 pytest -k real_models."""
    path = ROOT / "tests" / "recordings" / "renamed_controls.jsonl"
    model = Record(build_model(), path) if os.environ.get("RECORD") else Replay(path)
    portal.server.state.knobs["relabelled"], portal.finder = True, ControlFinder(model)
    portal.timeout = 30 if os.environ.get("RECORD") else portal.timeout
    patient = await portal.find_patient("Ava", "Thompson", date(1997, 7, 25))
    slot = (await portal.openings("follow_up", *week))[0]
    made = await portal.book(patient.id, slot, "knee")
    assert (made.start, made.status) == (slot.start, "booked")
    assert portal.renamed == {("textbox", "Date of birth"): "Birth date (MM/DD/YYYY)", ("button", "Search"): "Find patients",
                              ("button", "Show day"): "Go to date", ("button", "Book appointment"): "Save booking"}


async def test_a_real_model_says_none_of_these_when_nothing_fits():
    path = ROOT / "tests" / "recordings" / "no_such_control.jsonl"
    model = Record(build_model(), path) if os.environ.get("RECORD") else Replay(path)
    found = await ControlFinder(model).pick(old_name="Search", role="button", page_title="Patients", names=["Print list", "Delete patient", "Log out"])
    assert found is None and len(model.rows) == 1  # it was asked and said no, rather than failing to answer


def service_for(clinic, portal):
    return create_app(Service(clinic, portal, ScriptedModel(), Store(), Settings("https://x", "t", "p"), lambda: NOW))


async def test_the_service_signs_in_before_the_first_call(clinic, portal):
    app = service_for(clinic, portal)
    async with app.router.lifespan_context(app):
        assert len(portal.server.state.sessions) == 1


async def test_the_service_still_starts_when_the_portal_is_down(clinic, portal, caplog):
    portal.server.state.knobs["down"] = True
    app = service_for(clinic, portal)
    async with app.router.lifespan_context(app):
        assert "could not sign in to the portal at startup" in caplog.text


async def test_a_whole_call_through_the_portal(call_with, portal):
    call = await call_with(
        uses("find_patient", first_name="Daniel", last_name="Kim", date_of_birth="1975-01-30"),
        uses("find_openings", visit_type="annual_physical", from_date="2027-01-13", to_date="2027-01-13", part_of_day="afternoon"),
        says("Wednesday, January 13 at 1:30 PM with Dr. Raman, is that right?"), uses("book_appointment", opening="T1", about="yearly physical"),
        says("You're booked."), emr=portal, filler_after=10)
    await call.hear("Daniel Kim, January 30 1975, a physical tomorrow afternoon")
    await call.hear("yes")
    [booked] = [b for b in portal.server.state.data.bookings.values() if b.patient_id == "pat-kim"]
    assert (booked.slot_id, booked.note) == ("slot-raman-20270113-1330", "yearly physical")
    assert call.phone.spoken[-1] == "You're booked."


async def test_the_portal_going_down_during_a_call_gets_a_person(call_with, portal):
    call = await call_with(uses("find_patient", first_name="Maria", last_name="Lopez", date_of_birth="1984-03-12"),
                           uses("transfer_to_person", reason="scheduling_problem", summary="The schedule is down."), emr=portal, filler_after=10)
    portal.server.state.knobs["down"] = True
    await call.hear("Maria Lopez, March 12 1984")
    assert "scheduling_problem" in call.model.last_tool_result()["next"] and call.state == "handed_over"
