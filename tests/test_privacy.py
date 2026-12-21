"""What a caller says and who they are must not reach the logs."""

import logging

from .fakes import DOWN, says, uses

SECRETS = ("Maria", "Lopez", "1984", "03-12", "March", "divorce", "+15555550177", "0177", "pat-lopez")


async def test_logs_have_ids_and_events_only(call_with, fhir, caplog):
    caplog.set_level(logging.INFO, logger="clinic_agent")  # the service sets httpx to WARNING, see cli.serve
    call = await call_with(
        uses("find_patient", first_name="Maria", last_name="Lopez", date_of_birth="1984-03-12"), says("Hi Maria."),
        uses("list_appointments"), uses("transfer_to_person", reason="scheduling_problem", summary="Maria Lopez, going through a divorce."),
        says("Someone will call."), DOWN, staff={"+15555550121": "no_answer"})
    await call.hear("Maria Lopez, March 12 1984")
    fhir.server.state.faults["status"] = 503
    await call.hear("I'm going through a divorce and need to change things")
    await call.hear("chest pain")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "handoff 1, scheduling_problem" in text and "EmrUnavailable" in text and "model failed" in text
    assert [s for s in SECRETS if s in text] == []
