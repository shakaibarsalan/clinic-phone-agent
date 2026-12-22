import pytest

from clinic_agent import cli
from clinic_agent.build import SetupError, build_emr, build_model
from clinic_agent.config import load_clinic
from demo.data import DemoData
from demo.fhir_server.app import create_fhir_server

from .conftest import FIRST_DAY, NOW, ROOT, TZ, serve
from .fakes import ScriptedModel, says, uses

RIVERBEND = ROOT / "clinics" / "riverbend.yaml"


async def test_check_prints_who_picks_up_and_the_first_openings(monkeypatch, capsys):
    monkeypatch.setattr(cli, "datetime", type("Clock", (), {"now": staticmethod(lambda tz: NOW)}))
    async with serve(create_fhir_server(DemoData(FIRST_DAY, TZ))) as url:
        monkeypatch.setenv("FHIR_URL", f"{url}/fhir")
        assert await cli.check(load_clinic(RIVERBEND)) == 0
    out = capsys.readouterr().out
    assert "open right now: yes" in out and "closed: nobody, callback saved" in out
    assert "annual physical: first opening Tuesday, January 12 at 9:00 AM" in out


async def test_check_fails_when_the_schedule_cannot_be_reached(monkeypatch, capsys):
    monkeypatch.setenv("FHIR_URL", "http://127.0.0.1:9/fhir")
    assert await cli.check(load_clinic(RIVERBEND)) == 1
    assert "PROBLEM" in capsys.readouterr().out


async def test_a_simulated_call_ends_with_what_the_clinic_sees(monkeypatch, capsys, fhir):
    model = ScriptedModel(uses("transfer_to_person", reason="billing_or_records", summary="Charged twice."), says("Is this number best?"))
    lines = iter(["I was charged twice", ""])
    monkeypatch.setattr(cli, "build_model", lambda: model)
    monkeypatch.setattr(cli, "build_emr", lambda clinic, model: fhir)
    monkeypatch.setattr(cli, "datetime", type("Clock", (), {"now": staticmethod(lambda tz: NOW)}))
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))
    assert await cli.simulate(load_clinic(RIVERBEND), "voicemail", ":memory:") == 0
    out = capsys.readouterr().out
    assert "agent: Is this number best?" in out
    assert "handoff 1: billing_or_records (routine), decided by model: unanswered" in out
    assert "rang: +15555550131 not_accepted, +15555550121 not_accepted" in out
    assert "callback 1: +15555550177" in out and "call: caller hung up" in out


def test_missing_settings_are_named(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)  # away from a real .env
    for name in ("MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY", "PORTAL_USERNAME", "PORTAL_PASSWORD", "PUBLIC_URL", "TWILIO_AUTH_TOKEN", "STAFF_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SetupError, match="MODEL_API_KEY"):
        build_model()
    with pytest.raises(SetupError, match="PORTAL_USERNAME and PORTAL_PASSWORD"):
        build_emr(load_clinic(ROOT / "clinics" / "oakhill.yaml"))
    assert cli.main(["serve", str(RIVERBEND)]) == 1
    assert "set PUBLIC_URL, TWILIO_AUTH_TOKEN, STAFF_PASSWORD" in capsys.readouterr().err


def test_env_file_does_not_override_the_environment(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("# comment\nCPA_A=from file\nCPA_B = b \n\nnot a setting\n")
    monkeypatch.setenv("CPA_A", "from shell")
    monkeypatch.delenv("CPA_B", raising=False)
    cli.load_env(tmp_path / ".env")
    import os
    assert (os.environ["CPA_A"], os.environ.pop("CPA_B")) == ("from shell", "b")
