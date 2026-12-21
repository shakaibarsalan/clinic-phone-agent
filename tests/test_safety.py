import pytest

from clinic_agent.safety import mentions_self_harm, red_flag


@pytest.mark.parametrize("text, label", [
    ("I've got chest pain", "chest pain"), ("there's a tightness in my chest", "chest pain"), ("I think he's having a heart attack", "chest pain"),
    ("she can\u2019t breathe", "trouble breathing"), ("his lips are turning blue", "trouble breathing"), ("I'm short of breath", "trouble breathing"),
    ("her face is drooping", "signs of a stroke"), ("my right arm suddenly went numb", "signs of a stroke"),
    ("it won't stop bleeding", "severe bleeding"), ("he's coughing up blood", "severe bleeding"),
    ("she passed out", "loss of consciousness"), ("I can't wake him up", "loss of consciousness"),
    ("my toddler drank some bleach", "poisoning or overdose"), ("my throat is closing", "severe allergic reaction"),
    ("I want to end my life", "self-harm"),
    ("I had a heart attack in 2019. Now I have chest pain again.", "chest pain"),
])
def test_flags(text, label):
    assert red_flag(text).label == label


@pytest.mark.parametrize("text", [
    "no chest pain", "I don't have any chest pain", "I had a heart attack in 2019 and need my yearly check",
    "I used to get chest pains", "a chest X-ray follow-up", "I'm dying to see Dr. Shaw", "I'd like to book a visit", "",
])
def test_leaves_alone(text):
    assert red_flag(text) is None


def test_self_harm_wording():
    assert mentions_self_harm("Caller is having suicidal thoughts") and not mentions_self_harm("hurt her knee")
