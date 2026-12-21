"""What goes wrong with a FHIR server."""

from datetime import date

import httpx
import pytest

from clinic_agent.emr.base import EmrUnavailable, OpeningTaken, WriteNotConfirmed
from clinic_agent.emr.fhir import FhirEmr

from .conftest import NOW

MARIA = ("Maria", "Lopez", date(1984, 3, 12))


def flaky(emr, on_write):
    """The same server, with something else happening to writes."""
    inner = httpx.ASGITransport(app=emr.server)

    async def handle(request):
        return await on_write(request, inner) if request.method == "POST" else await inner.handle_async_request(request)

    return FhirEmr("http://fhir.test/fhir", http=httpx.AsyncClient(transport=httpx.MockTransport(handle)))


async def test_reading_from_a_server_that_is_down(fhir):
    fhir.server.state.faults["status"] = 503
    with pytest.raises(EmrUnavailable, match="HTTP 503"):
        await fhir.find_patient(*MARIA)


async def test_an_accepted_write_that_was_lost_is_unknown(fhir, week):
    slot = (await fhir.openings("follow_up", *week))[0]
    fhir.server.state.faults["lose_writes"] = True
    with pytest.raises(WriteNotConfirmed):
        await fhir.book("pat-thompson", slot, "")


async def test_no_answer_to_a_write_is_unknown_and_it_may_have_been_saved(fhir, week):
    async def saved_but_no_answer(request, inner):
        await inner.handle_async_request(request)
        raise httpx.ReadTimeout("no answer", request=request)

    slot = (await fhir.openings("follow_up", *week))[0]
    with pytest.raises(WriteNotConfirmed, match="ReadTimeout"):
        await flaky(fhir, saved_but_no_answer).book("pat-thompson", slot, "")
    assert len(await fhir.appointments("pat-thompson", NOW)) == 1


async def test_a_write_that_never_left_is_a_plain_failure(fhir, week):
    async def no_connection(request, inner):
        raise httpx.ConnectError("refused", request=request)

    slot = (await fhir.openings("follow_up", *week))[0]
    with pytest.raises(EmrUnavailable, match="could not connect"):
        await flaky(fhir, no_connection).book("pat-thompson", slot, "")


async def test_two_callers_after_the_same_time_only_one_gets_it(fhir, week):
    """The second write is refused by the server's version check, not by our earlier read."""
    slot = (await fhir.openings("follow_up", *week))[0]

    async def someone_else_first(request, inner):
        await fhir.book("pat-kim", slot, "")
        return await inner.handle_async_request(request)

    with pytest.raises(OpeningTaken):
        await flaky(fhir, someone_else_first).book("pat-thompson", slot, "")
    assert await fhir.appointments("pat-thompson", NOW) == []


async def test_token_is_sent(fhir):
    seen = []

    async def handle(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"resourceType": "Bundle"})

    emr = FhirEmr("http://x/fhir", token="abc", http=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    await emr.find_patient(*MARIA)
    assert seen == ["Bearer abc"]
