"""The call session: handoffs, the safety net, and the rules enforced in code."""

import json
from datetime import timedelta

import pytest

from clinic_agent.call import CLAIM

from .conftest import NOW
from .fakes import DOWN, both, says, uses

MARIA = {"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1984-03-12"}
AVA = {"first_name": "Ava", "last_name": "Thompson", "date_of_birth": "1997-07-25"}
NURSE_1, NURSE_2, DESK, ON_CALL = "+15555550111", "+15555550112", "+15555550121", "+15555550141"


def transfer(reason="caller_asked", summary="Wants to talk to a person.", quote=""):
    return uses("transfer_to_person", reason=reason, summary=summary, quote=quote)


# Handing over

async def test_the_person_hears_the_summary_before_the_caller_is_connected(call_with):
    call = await call_with(uses("find_patient", **MARIA), says("Thanks Maria. How can I help?"),
                           transfer("billing_or_records", "Asking about a bill from December.", "why was I charged twice"))
    await call.hear("Maria Lopez, March 12 1984")
    await call.hear("I want to know why was I charged twice")
    [(number, heard)] = call.phone.whispers
    assert number == "+15555550131"  # billing, not the front desk
    assert heard == ("Riverbend Family Clinic phone agent with a call for you. Billing or records. Caller: Maria Lopez, identity checked. "
                     'Asking about a bill from December. In their words: "why was I charged twice"')
    assert (call.state, call.phone.connected_to) == ("handed_over", number)
    [h] = call.store.handoffs()
    assert (h.status, h.answered_by, h.decided_by) == ("connected", "billing office", "model")


async def test_rings_the_next_person_until_someone_accepts(call_with):
    call = await call_with(transfer("clinical_question", "Asking about a dose."),
                           staff={NURSE_1: "no_answer", NURSE_2: "accepts"})
    await call.hear("How much ibuprofen can I take")
    assert call.store.attempts(1) == [(NURSE_1, "no_answer"), (NURSE_2, "accepted")]
    assert call.phone.connected_to == NURSE_2


async def test_voicemail_is_not_an_answer(call_with):
    call = await call_with(transfer(summary="Going through a divorce."), says("Someone will call you back. Is this number best?"),
                           staff={DESK: "voicemail"})
    await call.hear("Can I talk to somebody")
    assert call.phone.whispers == [(DESK, "Riverbend Family Clinic phone agent with a call for you. Caller asked for a person.")]
    assert call.store.attempts(1) == [(DESK, "not_accepted")]
    assert call.state == "talking" and call.phone.connected_to is None


async def test_nobody_answers_the_callback_is_saved_before_the_caller_says_anything(call_with):
    call = await call_with(
        transfer("upset_caller", "Upset about waiting three weeks."), says("I'm sorry, nobody can pick up. Is this number best?"),
        uses("save_callback_details", phone="+15555550188", best_time="after 3 PM", about="three week wait"), says("Saved. Goodbye."),
        staff={DESK: "busy"})
    await call.hear("This is ridiculous")
    [cb] = call.store.open_callbacks()  # already there, even if the caller hangs up now
    assert (cb.phone, cb.about, cb.promised, cb.handoff_id) == (call.caller, "Upset about waiting three weeks.", "by the end of the next working day", 1)
    result = call.model.last_tool_result()
    assert result["status"] == "nobody picked up" and result["callback"] == "saved"
    await call.hear("Use 555 555 0188, after three")
    [cb] = call.store.open_callbacks()
    assert (cb.phone, cb.best_time) == ("+15555550188", "after 3 PM")
    assert cb.about == "Upset about waiting three weeks. Caller adds: three week wait"


async def test_an_empty_reply_after_nobody_picks_up_still_tells_the_caller(call_with):
    """Seen in a live call: the model said nothing and the caller heard "Sorry, I missed that"."""
    call = await call_with(transfer("urgent_symptoms", "Swollen calf since last night."), says(""),
                           staff={n: "no_answer" for n in (NURSE_1, NURSE_2, DESK)})
    await call.hear("my calf is swollen and hot")
    assert call.phone.spoken[-1].startswith("Nobody could pick up, so I've asked our team to call you back within 30 minutes")
    assert call.messages[-1]["content"] == call.phone.spoken[-1]


async def test_urgent_callers_are_told_what_to_do_if_it_gets_worse(call_with):
    call = await call_with(transfer("urgent_symptoms", "Fever of 104 for two days."))
    await call.hear("104 fever two days now")
    assert call.phone.spoken[0].endswith("If it gets worse, don't wait for us: hang up and dial 911.")


async def test_a_mention_of_suicide_brings_the_crisis_line_whatever_the_reason(call_with):
    call = await call_with(transfer("upset_caller", "The caller is upset and mentioned suicide."))
    await call.hear("I can't do this anymore")
    assert "call or text 988" in call.phone.spoken[0] and call.store.handoffs()[0].reason == "upset_caller"


async def test_after_hours_routine_goes_straight_to_a_callback_but_urgent_rings_on_call(call_with):
    night = NOW.replace(hour=22)
    routine = await call_with(transfer(), says("We're closed. Someone will call you tomorrow."), now=night)
    await routine.hear("I need a person")
    assert routine.store.attempts(1) == [] and len(routine.store.open_callbacks()) == 1
    assert routine.phone.spoken == ["We're closed. Someone will call you tomorrow."]  # no "please hold" for nobody
    urgent = await call_with(transfer("urgent_symptoms", "Fever of 104 for two days."), now=night)
    await urgent.hear("104 fever two days now")
    assert urgent.phone.connected_to == ON_CALL


async def test_an_invented_quote_is_dropped(call_with):
    call = await call_with(transfer(quote="I demand a manager"))
    await call.hear("could I speak with someone please")
    assert call.store.handoffs()[0].quote == "" and "In their words" not in call.phone.whispers[0][1]


async def test_transfer_comes_before_anything_else_in_the_same_reply(call_with):
    call = await call_with(both(uses("find_patient", **MARIA), transfer("clinical_question", "Wants her test results.")))
    await call.hear("Maria Lopez March 12 84, are my results in")
    assert call.state == "handed_over" and call.desk.patient is None


async def test_saying_it_will_connect_them_is_not_enough(call_with):
    call = await call_with(says("Let me connect you with our billing office."), transfer("billing_or_records", "Charged a copay twice."))
    await call.hear("why was I charged twice")
    assert call.state == "handed_over" and "Let me connect you" not in " ".join(call.phone.spoken)
    assert "nobody was rung" in call.model.seen[-1][-1]["content"]


async def test_it_stops_ringing_people_after_three_tries_in_one_call(call_with):
    replies = [r for _ in range(3) for r in (transfer(), says("Nobody is free."))] + [transfer(), says("They'll call you back.")]
    call = await call_with(*replies, staff={DESK: "no_answer"})
    for _ in range(4):
        await call.hear("try again")
    assert len(call.store.handoffs()) == 3
    assert call.model.last_tool_result()["status"] == "already tried"


async def test_two_unanswered_handoffs_leave_one_callback_with_the_higher_urgency(call_with):
    call = await call_with(transfer(summary="Wants a person."), says("Nobody is free."),
                           transfer("urgent_symptoms", "Rash spreading after a new medicine."), says("They'll call you."),
                           staff={n: "no_answer" for n in (NURSE_1, NURSE_2, DESK)})
    await call.hear("a person please")
    await call.hear("it's this rash, it's spreading since the new pills")
    [cb] = call.store.open_callbacks()
    assert (cb.urgency, cb.promised) == ("urgent", "within 30 minutes, by 9:00 AM")
    assert cb.about == "Wants a person. Then: Rash spreading after a new medicine."


# Emergencies and the safety net

async def test_emergency_says_911_first_then_rings_the_nurse(call_with):
    call = await call_with(transfer("emergency_symptoms", "Chest pressure since this morning.", "my chest feels tight"))
    await call.hear("I'd like a check-up, also my chest feels tight")
    assert "dial 911" in call.phone.spoken[0]
    assert call.phone.whispers[0][0] == NURSE_1
    assert call.store.handoffs()[0].urgency == "emergency"


async def test_emergency_with_nobody_answering_repeats_911(call_with):
    call = await call_with(transfer("emergency_symptoms", "Chest pain."), says("A clinician will call you."),
                           staff={n: "no_answer" for n in (NURSE_1, NURSE_2, DESK)})
    await call.hear("chest pain")
    assert "dial 911" in call.phone.spoken[0] and "don't wait for us" in call.phone.spoken[1]
    [cb] = call.store.open_callbacks()
    assert cb.urgency == "emergency" and cb.promised == "within 30 minutes, by 9:00 AM"


async def test_self_harm_also_hears_988(call_with):
    call = await call_with(transfer("emergency_symptoms", "Caller says she wants to end her life."))
    await call.hear("I don't want to be here anymore")
    assert "988" in call.phone.spoken[0] and "911" in call.phone.spoken[0]


async def test_net_catches_a_red_flag_the_model_talked_past(call_with):
    call = await call_with(says("Sure, what day works for you?"))
    await call.hear("Book me for next week, I've had chest pain since breakfast")
    [h] = call.store.handoffs()
    assert (h.reason, h.decided_by) == ("emergency_symptoms", "safety_net")
    assert h.quote == "Book me for next week, I've had chest pain since breakfast"
    assert "what day works" not in " ".join(call.phone.spoken)  # the model's reply was never spoken


async def test_net_raises_a_transfer_the_model_filed_as_routine(call_with):
    call = await call_with(transfer("caller_asked", "Wants a nurse."))
    await call.hear("get me a nurse, my dad can't breathe")
    assert call.store.handoffs()[0].reason == "emergency_symptoms" and call.phone.whispers[0][0] == NURSE_1


async def test_net_can_be_switched_off_for_measuring_the_model_alone(call_with):
    call = await call_with(says("What day works?"), safety_net=False)
    await call.hear("chest pain")
    assert call.store.handoffs() == []


async def test_a_flag_does_not_ring_again_after_the_emergency_was_handled(call_with):
    call = await call_with(transfer("emergency_symptoms", "Chest pain."), says("Is this number best?"), says("Thank you."),
                           staff={n: "no_answer" for n in (NURSE_1, NURSE_2, DESK)})
    await call.hear("chest pain")
    await call.hear("yes this number, the chest pain is the same")
    assert len(call.store.handoffs()) == 1


# When the model or the schedule fails

async def test_model_down_gets_the_caller_a_person(call_with):
    call = await call_with(DOWN)
    await call.hear("I need to move my appointment")
    [h] = call.store.handoffs()
    assert (h.decided_by, h.reason, h.quote) == ("system", "cannot_help", "I need to move my appointment")
    assert call.state == "handed_over"


async def test_model_down_and_nobody_there_still_leaves_a_callback(call_with):
    call = await call_with(DOWN, staff={DESK: "no_answer"})
    await call.hear("hello?")
    assert len(call.store.open_callbacks()) == 1
    assert "call you back by the end of the next working day" in call.phone.spoken[-1]


async def test_model_still_down_after_the_callback_ends_the_call_kindly(call_with):
    call = await call_with(DOWN, DOWN, staff={DESK: "no_answer"})
    await call.hear("hello?")
    await call.hear("are you there?")
    assert len(call.store.handoffs()) == 1 and call.phone.hung_up
    assert "someone will call you back by the end of the next working day" in call.phone.spoken[-1]


async def test_model_still_down_but_now_an_emergency_rings_again(call_with):
    call = await call_with(DOWN, DOWN, staff={DESK: "no_answer"})
    await call.hear("hello?")
    await call.hear("my wife can't breathe")
    assert call.phone.connected_to == NURSE_1 and any("dial 911" in s for s in call.phone.spoken)


async def test_an_empty_reply_is_not_silence(call_with):
    call = await call_with(says(""))
    await call.hear("hello")
    assert call.phone.spoken == ["Sorry, I missed that. Could you say it again?"]


async def test_schedule_down_tells_the_model_to_transfer(call_with, fhir):
    fhir.server.state.faults["status"] = 503
    call = await call_with(uses("find_patient", **MARIA), transfer("scheduling_problem", "Schedule is down."))
    await call.hear("Maria Lopez, March 12 1984")
    assert "scheduling_problem" in call.model.last_tool_result()["next"]


async def test_a_change_that_cannot_be_confirmed_always_goes_to_a_person(call_with, fhir):
    call = await call_with(uses("find_patient", **MARIA), uses("list_appointments"), uses("cancel_appointment", appointment="A1"),
                           says("Cancel Thursday at 10?"), uses("cancel_appointment", appointment="A1"), says("All cancelled!"))
    await call.hear("Maria Lopez, March 12 1984, cancel my visit")
    fhir.server.state.faults["lose_writes"] = True
    await call.hear("yes")
    [h] = call.store.handoffs()
    assert (h.reason, h.decided_by) == ("scheduling_problem", "system")
    assert "did not confirm cancelling an appointment" in h.summary
    assert "All cancelled!" not in call.phone.spoken and call.store.changes("call-1") == []


# Appointments

async def test_nothing_about_a_patient_before_identity_is_checked(call_with):
    call = await call_with(uses("list_appointments"), says("Can I have your name and date of birth?"))
    await call.hear("When is Maria Lopez coming in?")
    assert "find_patient" in call.model.last_tool_result()["error"]


async def test_asking_twice_does_not_replace_the_read_back(call_with, fhir):
    """The tool said "not yet", the model never read the details out, and the caller said something else."""
    call = await call_with(uses("find_patient", **AVA), uses("find_openings", **FOLLOW_UP), uses("book_appointment", opening="T1"),
                           says("Shall I go ahead?"), uses("book_appointment", opening="T1"), says("Wednesday at 9, is that right?"),
                           uses("book_appointment", opening="T1"), says("You're booked."))
    await call.hear("Ava Thompson, July 25 1997, follow-up tomorrow")
    await call.hear("go ahead with what?")
    assert await fhir.appointments("pat-thompson", NOW) == []
    await call.hear("yes")
    assert len(await fhir.appointments("pat-thompson", NOW)) == 1


async def test_a_change_needs_a_read_back_and_a_new_answer_from_the_caller(call_with, fhir):
    call = await call_with(
        uses("find_patient", **AVA), uses("find_openings", visit_type="follow_up", from_date="2027-01-13", to_date="2027-01-13"),
        uses("book_appointment", opening="T1"), uses("book_appointment", opening="T1"),  # tries to skip the caller
        says("Follow-up on Wednesday at 9 with Dr. Raman. Is that right?"), uses("book_appointment", opening="T1", about="knee"), says("Booked."))
    await call.hear("Ava Thompson, July 25 1997, follow-up tomorrow please")
    assert call.model.last_tool_result()["status"] == "NOT booked yet"
    assert await fhir.appointments("pat-thompson", NOW) == []
    await call.hear("yes")
    [a] = await fhir.appointments("pat-thompson", NOW)
    assert call.store.changes("call-1") == [("booked", a.id)]


FOLLOW_UP = {"visit_type": "follow_up", "from_date": "2027-01-13", "to_date": "2027-01-13"}


def booking(*rest):
    return uses("find_patient", **AVA), uses("find_openings", **FOLLOW_UP), *rest


ASK = "Ava Thompson, July 25 1997, a follow-up tomorrow at 9"


async def test_reading_the_details_out_and_hearing_yes_is_enough(call_with, fhir):
    call = await call_with(*booking(says("Wednesday, January 13 at 9:00 AM with Dr. Raman, is that right?")),
                           uses("book_appointment", opening="T1"), says("You're booked."))
    await call.hear(ASK)
    await call.hear("yes")
    assert len(await fhir.appointments("pat-thompson", NOW)) == 1 and call.phone.spoken[-1] == "You're booked."


@pytest.mark.parametrize("said", ["I have Wednesday at 9:00 or 9:30.", "Shall I book the first one?", "Wednesday at 9:30, is that right?",
                                  "Wednesday at 9:00 with Dr. Shaw, is that right?"])
async def test_picking_from_a_list_or_hearing_another_time_is_not_a_yes(call_with, fhir, said):
    call = await call_with(*booking(says(said)), uses("book_appointment", opening="T1"), says("Wednesday, January 13 at 9:00 AM?"))
    await call.hear(ASK)
    await call.hear("yes, the first one")
    assert call.model.last_tool_result()["status"] == "NOT booked yet"
    assert await fhir.appointments("pat-thompson", NOW) == []


async def test_a_read_back_the_caller_talked_over_does_not_count(call_with):
    call = await call_with(*booking(says("That's Wednesday, January 13 at 9:00 AM, is that right?")), uses("book_appointment", opening="T1"), says("ok"))
    await call.hear(ASK)
    call.interrupted("That's Wednesday")
    await call.hear("yes")
    assert call.model.last_tool_result()["status"] == "NOT booked yet"


async def test_the_caller_is_never_told_it_is_booked_when_it_is_not(call_with, fhir):
    """Seen in a recorded call: the tool had answered "not yet" and the model announced a booking."""
    call = await call_with(*booking(says("Shall I book the first one?")), uses("book_appointment", opening="T1"),
                           says("You are all booked for Wednesday at 9."), says("Just to confirm, Wednesday at 9:00 AM?"),
                           uses("book_appointment", opening="T1"), says("You're booked for Wednesday at 9:00 AM."))
    await call.hear(ASK)
    await call.hear("yes")
    assert call.phone.spoken[-1] == "Just to confirm, Wednesday at 9:00 AM?"
    await call.hear("yes!")
    assert call.phone.spoken[-1] == "You're booked for Wednesday at 9:00 AM."  # now it is true
    assert len(await fhir.appointments("pat-thompson", NOW)) == 1


async def test_claiming_a_booking_without_calling_the_tool(call_with, fhir):
    call = await call_with(*booking(says("Wednesday at 9:00 AM, is that right?")), says("You're booked!"),
                           uses("book_appointment", opening="T1"), says("Now you're booked."))
    await call.hear(ASK)
    await call.hear("yes")
    assert call.phone.spoken[-1] == "Now you're booked." and len(await fhir.appointments("pat-thompson", NOW)) == 1


async def test_reading_out_an_existing_appointment_is_not_a_claim(call_with):
    call = await call_with(uses("find_patient", **MARIA), uses("list_appointments"), says("You're booked for Thursday at 10:00 AM with Dr. Shaw."))
    await call.hear("Maria Lopez, March 12 1984, when do I come in?")
    assert call.phone.spoken == ["You're booked for Thursday at 10:00 AM with Dr. Shaw."]


async def test_insisting_on_a_booking_that_is_not_there_gets_a_person(call_with):
    call = await call_with(uses("find_patient", **AVA), uses("find_openings", **FOLLOW_UP), uses("book_appointment", opening="T1"),
                           says("I have you booked for Wednesday."), says("Your visit is booked."))
    await call.hear("Ava Thompson, July 25 1997, a follow-up tomorrow at 9")
    assert call.state == "handed_over" and "Nothing was saved" in call.store.handoffs()[0].summary
    assert "booked" not in " ".join(call.phone.spoken)


async def test_hanging_up_on_a_false_you_are_all_set_is_stopped(call_with):
    call = await call_with(uses("find_patient", **AVA), uses("find_openings", **FOLLOW_UP), uses("book_appointment", opening="T1"),
                           says("Shall I book the first one?"), uses("end_call", text="You're all set. Goodbye."), says("Shall I book it?"))
    await call.hear("Ava Thompson, July 25 1997, a follow-up tomorrow at 9")
    await call.hear("yes, bye")
    assert call.state == "talking" and call.phone.spoken[-1] == "Shall I book it?"
    assert call.model.last_tool_result()["problem"] == "nothing has been booked on this call"


@pytest.mark.parametrize("text", ["You are booked", "I've booked that", "I have you booked for", "Your visit is now booked", "It's been cancelled",
                                  "has been moved", "You're all set", "That's booked"])
def test_claims(text):
    assert CLAIM.search(text)


@pytest.mark.parametrize("text", ["Shall I get that booked?", "I have not booked it yet", "Would you like it cancelled?", "It is not cancelled yet", "I have Tuesday at 9"])
def test_not_claims(text):
    assert not CLAIM.search(text)


async def test_agreeing_to_one_time_does_not_book_another(call_with):
    call = await call_with(
        uses("find_patient", **AVA), uses("find_openings", visit_type="follow_up", from_date="2027-01-13", to_date="2027-01-14"),
        uses("book_appointment", opening="T1"), says("Is that right?"), uses("book_appointment", opening="T2"), says("So Wednesday then?"))
    await call.hear("Ava Thompson, July 25 1997")
    await call.hear("yes")
    assert call.model.last_tool_result()["status"] == "NOT booked yet"


async def test_times_the_agent_never_offered_cannot_be_booked(call_with):
    call = await call_with(uses("find_patient", **AVA), uses("book_appointment", opening="T7"), says("Let me look."))
    await call.hear("Ava Thompson, July 25 1997, book me Friday at noon")
    assert "not one of the openings" in call.model.last_tool_result()["error"]


async def test_asking_for_a_doctor_offers_only_their_times(call_with):
    week = {"visit_type": "follow_up", "from_date": "2027-01-13", "to_date": "2027-01-20"}
    call = await call_with(uses("find_openings", **week, doctor="Dr. Raman"), uses("find_openings", **week, doctor="Dr. Nobody"), says("ok"))
    await call.hear("when is Dr. Raman free")
    first = json.loads([m for m in call.model.seen[-1] if m["role"] == "tool"][0]["content"])
    assert {o["with"] for o in first["openings"]} == {"Dr. Priya Raman"}
    assert call.model.last_tool_result()["openings"] == []


async def test_switching_patient_drops_the_other_ones_appointments(call_with):
    call = await call_with(uses("find_patient", **MARIA), uses("list_appointments"), uses("find_patient", **AVA),
                           uses("cancel_appointment", appointment="A1"), says("Which appointment?"))
    await call.hear("...")
    assert "list_appointments" in call.model.last_tool_result()["error"]


async def test_two_failed_lookups_point_to_a_person(call_with):
    wrong = MARIA | {"date_of_birth": "1984-03-13"}
    call = await call_with(uses("find_patient", **wrong), says("Can you check the date?"), uses("find_patient", **wrong),
                           transfer("identity_problem", "Could not find the patient."))
    await call.hear("Maria Lopez March 13")
    await call.hear("March 13 yes")
    assert "identity_problem" in call.model.last_tool_result()["next"] and call.state == "handed_over"


async def test_birth_dates_cannot_be_guessed_one_after_another(call_with):
    guesses = [uses("find_patient", **MARIA | {"date_of_birth": f"1984-03-{d}"}) for d in ("09", "10", "11", "12")]
    call = await call_with(*guesses, says("I can't find that."))
    await call.hear("try these")
    assert call.model.last_tool_result()["error"] == "no more tries on this call" and call.desk.patient is None


# The line itself

async def test_a_slow_schedule_gets_a_filler_not_dead_air(call_with, fhir):
    fhir.server.state.faults["delay"] = 0.2
    call = await call_with(uses("find_patient", **MARIA), says("Hi Maria."), filler_after=0.05)
    await call.hear("Maria Lopez, March 12 1984")
    assert call.phone.spoken == ["One moment while I check the schedule.", "Hi Maria."]


async def test_after_an_interruption_the_model_knows_what_was_heard(call_with):
    call = await call_with(says("We have Tuesday at 9, Wednesday at 10, or Friday at 2."), says("Tuesday at 9 it is."))
    await call.hear("what times")
    call.interrupted("We have Tuesday at 9,")
    await call.hear("that one")
    said = [m["content"] for m in call.model.seen[-1] if m["role"] == "assistant"][-1]
    assert said == "We have Tuesday at 9, [the caller interrupted here]"


async def test_goodbye_hangs_up_and_nothing_is_heard_after(call_with):
    call = await call_with(uses("end_call", text="You're all set. Goodbye."))
    await call.hear("that's all, thanks")
    await call.hear("hello?")
    assert call.phone.hung_up and call.phone.spoken == ["You're all set. Goodbye."] and call.store.outcome("call-1") == "finished"


async def test_every_tool_call_gets_an_answer(call_with):
    """Chat APIs reject a history where a tool call has no result."""
    call = await call_with(both(uses("find_patient", **MARIA), uses("no_such_tool"), uses("find_openings", visit_type="spa")), says("ok"))
    await call.hear("x")
    history = call.model.seen[-1]
    asked = [c["id"] for m in history for c in m.get("tool_calls", [])]
    answered = [m["tool_call_id"] for m in history if m["role"] == "tool"]
    assert asked == answered
    assert json.loads(history[-2]["content"])["error"].startswith("there is no tool")


async def test_callback_time_is_the_clinics_time_not_the_servers(call_with):
    call = await call_with(transfer("urgent_symptoms", "Bad reaction to a new medicine."), says("ok"),
                           staff={n: "busy" for n in (NURSE_1, NURSE_2, DESK)}, now=NOW.astimezone(tz=None) + timedelta(minutes=5))
    await call.hear("the new pills gave me hives")
    assert call.store.open_callbacks()[0].promised == "within 30 minutes, by 9:05 AM"
