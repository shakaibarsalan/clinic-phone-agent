"""One set of tests for every scheduling system: the in-memory FHIR server, a real
HAPI FHIR server (when HAPI_URL is set) and the web portal driven by a browser."""

from datetime import date, timedelta

import pytest

from clinic_agent.emr.base import NotFound, OpeningTaken

from .conftest import NOW


@pytest.fixture(params=["fhir", "portal", pytest.param("hapi", marks=pytest.mark.hapi)])
def emr(request):
    return request.getfixturevalue(request.param)


async def test_find_patient_needs_the_exact_birth_date(emr):
    p = await emr.find_patient("Maria", "Lopez", date(1984, 3, 12))
    assert (p.id, p.last_name) == ("pat-lopez", "Lopez")
    assert await emr.find_patient("Maria", "Lopez", date(1984, 3, 13)) is None


async def test_find_patient_forgives_a_misheard_name_but_not_a_different_one(emr):
    assert (await emr.find_patient("James", "Oka for", date(1961, 11, 2))).id == "pat-okafor"
    assert (await emr.find_patient("Bob", "Hayes", date(1948, 5, 17))).id == "pat-hayes"
    assert await emr.find_patient("Maria", "Santos", date(1984, 3, 12)) is None


async def test_same_name_is_told_apart_by_birth_date(emr):
    assert (await emr.find_patient("John", "Smith", date(1987, 6, 30))).id == "pat-smith-b"


async def test_openings_are_free_in_order_and_right_for_the_visit(emr, week):
    slots = await emr.openings("annual_physical", *week)
    assert slots and [s.start for s in slots] == sorted(s.start for s in slots)
    assert all(week[0] <= s.start < week[1] for s in slots)
    assert not [s for s in slots if (s.start.hour, s.start.minute) in ((15, 30), (16, 0))]  # short visits only
    assert "slot-shaw-20270112-1330" not in {s.id for s in slots}  # blocked


async def test_book_then_it_is_on_the_patients_list_and_the_slot_is_gone(emr, week):
    slot = (await emr.openings("follow_up", *week))[0]
    made = await emr.book("pat-thompson", slot, "ear pain check")
    assert (made.patient_id, made.start, made.clinician, made.status) == ("pat-thompson", slot.start, slot.clinician, "booked")
    assert [a.id for a in await emr.appointments("pat-thompson", NOW)] == [made.id]
    assert slot.id not in {s.id for s in await emr.openings("follow_up", *week)}


async def test_a_slot_taken_in_the_meantime_is_refused(emr, week):
    slot = (await emr.openings("follow_up", *week))[0]
    await emr.book("pat-thompson", slot, "")
    with pytest.raises(OpeningTaken):
        await emr.book("pat-kim", slot, "")
    assert await emr.appointments("pat-kim", NOW) == []


async def test_reschedule_moves_it_and_frees_the_old_time(emr, week):
    [appt] = await emr.appointments("pat-lopez", NOW)
    new = [s for s in await emr.openings("follow_up", appt.start, week[1]) if s.start > appt.start][0]
    moved = await emr.reschedule(appt, new)
    assert (moved.id, moved.start, moved.clinician) == (appt.id, new.start, new.clinician)
    again = await emr.openings("follow_up", appt.start, appt.start + timedelta(minutes=5))
    assert "Dr. Alan Shaw" in {s.clinician for s in again}


async def test_cancel_frees_the_time(emr):
    [appt] = await emr.appointments("pat-lopez", NOW)
    assert (await emr.cancel(appt, "feeling better")).status == "cancelled"
    assert await emr.appointments("pat-lopez", NOW) == []
    again = await emr.openings("follow_up", appt.start, appt.start + timedelta(minutes=5))
    assert "Dr. Alan Shaw" in {s.clinician for s in again}


async def test_cancelling_something_that_does_not_exist(emr):
    [appt] = await emr.appointments("pat-lopez", NOW)
    with pytest.raises(NotFound):
        await emr.cancel(type(appt)(**{**appt.__dict__, "id": "appt-999"}), "")
