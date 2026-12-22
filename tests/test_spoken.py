from datetime import datetime

import pytest

from clinic_agent.spoken import spoken_time, times_in, was_read_out

NOW = datetime(2027, 1, 12, 8, 30)
WED_9, WED_930, THU_10 = datetime(2027, 1, 13, 9), datetime(2027, 1, 13, 9, 30), datetime(2027, 1, 14, 10)


@pytest.mark.parametrize("text, times", [
    ("9:00 AM or 1:30 PM", {(9, 0), (1, 30)}), ("9 a.m. on January 14", {(9, 0)}), ("at nine o'clock or nine thirty", {(9, 0), (9, 30)}),
    ("ten in the morning", {(10, 0)}), ("Wednesday at 9 or 10", {(9, 0), (10, 0)}), ("at nine thirty", {(9, 30)}), ("at nine", {(9, 0)}), ("at noon", {(0, 0)}),
    ("this afternoon at 123 Main Street", set()), ("12:00 PM", {(0, 0)}), ("within 30 minutes on January 13", set()), ("the first one, for two people", set()),
])
def test_times_in(text, times):
    assert times_in(text) == times


@pytest.mark.parametrize("text", [
    "Wednesday, January 13 at 9:00 AM with Dr. Raman. Is that right?", "That's January 13th at nine in the morning, correct?", "So tomorrow at 9 AM?", "Wednesday at 9, is that right?",
])
def test_read_out(text):
    assert was_read_out(text, WED_9, now=NOW, doctors=("Dr. Priya Raman",))


@pytest.mark.parametrize("text", [
    "I have Wednesday at 9:00 or 9:30.", "Wednesday at 9 or 10?", "Wednesday at 9:30 AM, is that right?", "Thursday at 9:00 AM?", "At 9:00 AM?", "January 130 at 9:00 AM", "Is that right?", "",
])
def test_not_read_out(text):
    assert not was_read_out(text, WED_9, now=NOW)


def test_naming_another_doctor_is_not_reading_this_one_out():
    text = "Wednesday at 9:00 AM with Dr. {}, is that right?"
    assert was_read_out(text.format("Raman"), WED_9, now=NOW, doctors=("Dr. Priya Raman",))
    assert was_read_out(text.format("Priya Raman"), WED_9, now=NOW, doctors=("Dr. Priya Raman",))
    assert not was_read_out(text.format("Shaw"), WED_9, now=NOW, doctors=("Dr. Priya Raman",))


def test_a_move_may_mention_the_old_time():
    text = "Move it from Thursday at 10:00 AM to Wednesday at 9:30 AM?"
    assert was_read_out(text, WED_930, now=NOW, others=(THU_10,)) and not was_read_out(text, WED_930, now=NOW)


def test_what_we_say_is_recognized():
    for at in (WED_9, WED_930, THU_10):
        assert was_read_out(spoken_time(at), at, now=NOW)
