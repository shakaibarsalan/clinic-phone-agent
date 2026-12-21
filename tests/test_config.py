from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError

from clinic_agent.config import REASONS, Clinic, load_clinic

from .conftest import ROOT

CLINICS = sorted((ROOT / "clinics").glob("*.yaml"))


@pytest.mark.parametrize("path", CLINICS, ids=lambda p: p.stem)
def test_every_clinic_file_loads_and_someone_picks_up_for_every_reason(path):
    clinic = load_clinic(path)
    assert "911" in clinic.greeting
    for day in range(11, 18):
        for hour in (3, 10, 15, 23):
            at = datetime(2027, 1, day, hour, tzinfo=clinic.tz)
            for reason in REASONS:
                lines = clinic.lines_for(reason, at)
                assert lines or (not clinic.is_open(at) and reason not in ("emergency_symptoms", "urgent_symptoms"))


@pytest.mark.parametrize("change, message", [
    (lambda c: c["routes"].pop("upset_caller"), "no route for: upset_caller"),
    (lambda c: c["routes"]["emergency_symptoms"].pop("closed"), "needs someone to ring when the clinic is closed"),
    (lambda c: c["routes"]["new_patient"].update(open=["reception"]), "unknown staff line 'reception'"),
    (lambda c: c["staff"]["nurse"].update(numbers=["555-0111"]), "not an E.164 phone number"),
    (lambda c: c["hours"].pop("sun"), "hours must list every day"),
    (lambda c: c["hours"].update(mon={"opens": "17:00", "closes": "08:00"}), "opens must be before closes"),
    (lambda c: c.update(timezone="America/Springfield"), "No time zone found"),
    (lambda c: c.update(greting="typo"), "Extra inputs are not permitted"),
])
def test_mistakes_in_a_clinic_file_are_caught_before_the_first_call(change, message):
    raw = yaml.safe_load((ROOT / "clinics" / "riverbend.yaml").read_text())
    change(raw)
    with pytest.raises((ValidationError, KeyError), match=message):
        Clinic.model_validate(raw)


def test_open_hours_are_the_clinics_local_time():
    clinic = load_clinic(ROOT / "clinics" / "oakhill.yaml")
    in_denver = datetime(2027, 1, 12, 17, 0, tzinfo=ZoneInfo("America/Denver"))
    assert clinic.is_open(in_denver) and clinic.is_open(in_denver.astimezone(ZoneInfo("Asia/Karachi")))
    assert not clinic.is_open(in_denver.replace(hour=18))


def test_addresses_come_from_the_environment(monkeypatch):
    path = ROOT / "clinics" / "riverbend.yaml"
    monkeypatch.setenv("FHIR_URL", "https://fhir.example/r4")
    assert load_clinic(path).emr.url == "https://fhir.example/r4"
    monkeypatch.setenv("FHIR_URL", "")
    assert load_clinic(path).emr.url == "http://localhost:8090/fhir"
