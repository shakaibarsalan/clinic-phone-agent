import json

import httpx
import pytest

from clinic_agent.llm.chat import CassetteMiss, ModelError, OpenAICompatible, Record, Replay

from .fakes import ScriptedModel, says

HELLO = [{"role": "user", "content": "hello"}]


def client(*responses, **kw):
    queue = list(responses)
    return OpenAICompatible(base_url="http://m/v1", model="m", api_key="k", http=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: queue.pop(0))), **kw)


def ok(**message):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", **message}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


async def test_one_retry_then_an_answer():
    reply = await client(httpx.Response(503), ok(content=" hi ")).reply(HELLO, [])
    assert (reply.text, reply.usage) == ("hi", {"in": 5, "out": 2})


async def test_does_not_keep_the_caller_waiting_for_a_rate_limit():
    with pytest.raises(ModelError, match="HTTP 429"):
        await client(httpx.Response(429, headers={"retry-after": "40"}), ok(content="too late")).reply(HELLO, [])


async def test_gives_up_with_a_message_that_is_safe_to_log():
    with pytest.raises(ModelError) as err:
        await client(httpx.Response(400, text="bad request: hello")).reply(HELLO, [])
    assert str(err.value) == "HTTP 400" and "hello" in err.value.body


async def test_provider_data_on_tool_calls_is_kept_for_the_next_request():
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}, "extra_content": {"google": {"thought_signature": "abc"}}}
    reply = await client(ok(content=None, tool_calls=[call | {"index": 0}])).reply(HELLO, [])
    assert reply.message == {"role": "assistant", "content": "", "tool_calls": [call]}


async def test_record_then_replay_and_any_change_is_a_miss(tmp_path):
    path = tmp_path / "c.jsonl"
    recorder = Record(ScriptedModel(says("hi")), path)
    await recorder.reply(HELLO, [])
    await recorder.reply(HELLO, [])  # not asked twice: the script has one reply
    replay = Replay(path)
    assert (await replay.reply(HELLO, [])).text == "hi" and replay.name == "scripted"
    with pytest.raises(CassetteMiss):
        await replay.reply([{"role": "user", "content": "hello!"}], [])


async def test_drop_unused(tmp_path):
    path = tmp_path / "c.jsonl"
    first = Record(ScriptedModel(says("old"), says("kept")), path)
    await first.reply([{"role": "user", "content": "old"}], [])
    await first.reply(HELLO, [])
    second = Record(ScriptedModel(), path)
    await second.reply(HELLO, [])
    second.drop_unused()
    assert [json.loads(line).get("message", {}).get("content") for line in path.read_text().splitlines()] == [None, "kept"]


def test_an_empty_recording_is_an_error(tmp_path):
    with pytest.raises(CassetteMiss):
        Replay(tmp_path / "missing.jsonl")
