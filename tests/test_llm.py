# version: 0.1.0
import pytest

from fakes import FakeOpenAI, api_error, completion, connection_error
from newser.config import MODEL_KEYS, Llm
from newser.llm import DATA_NOTICE, LLM, LLMError


def make_llm(*replies):
    cfg = Llm("http://llm.test/v1", "key", {key: f"model-{key}" for key in MODEL_KEYS})
    client = FakeOpenAI(*replies)
    llm = LLM(cfg, client)
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    llm._sleep = sleep
    return llm, client, delays


async def test_ask_json_strips_fences_and_adds_the_data_notice():
    llm, client, _ = make_llm(completion('```json\n{"a": 1}\n```'))
    assert await llm.ask_json("sorter", "Task.", "text") == {"a": 1}
    assert client.requests[0]["model"] == "model-sorter"
    assert client.requests[0]["messages"][0]["content"] == f"Task.\n\n{DATA_NOTICE}"


async def test_ask_json_requests_once_more_then_raises():
    llm, client, _ = make_llm(completion("no"), completion("[1]"))
    with pytest.raises(LLMError, match="no JSON object"):
        await llm.ask_json("sorter", "s", "u")
    assert len(client.requests) == 2


async def test_network_429_and_5xx_get_three_attempts():
    llm, client, delays = make_llm(api_error(429), connection_error(), api_error(503))
    with pytest.raises(LLMError, match="3 attempts"):
        await llm.ask_text("summarize", "s", "u")
    assert len(client.requests) == 3
    assert delays == [2, 4]


async def test_other_http_errors_are_not_retried():
    llm, client, _ = make_llm(api_error(400))
    with pytest.raises(LLMError, match="HTTP 400"):
        await llm.ask_text("summarize", "s", "u")
    assert len(client.requests) == 1


async def test_agent_runs_tools_up_to_the_limit():
    searched = []

    async def search(query):
        searched.append(query)
        return {"hits": 1}

    async def broken():
        raise ValueError("boom")

    tools = [({"name": "search", "parameters": {}}, search), ({"name": "broken"}, broken)]
    llm, client, _ = make_llm(
        completion(tool_calls=[("search", {"query": "a"})]),
        completion(tool_calls=[("broken", {}), ("search", {"query": "b"}), ("search", {"query": "c"})]),
        completion('{"verdict": "confirmed"}'),
    )
    assert await llm.run_agent("factcheck", "s", "u", tools, 3) == {"verdict": "confirmed"}
    assert searched == ["a", "b"]
    assert "tool_choice" not in client.requests[0]
    assert client.requests[-1]["tool_choice"] == "none"
    messages = client.requests[-1]["messages"]
    results = [m["content"] for m in messages if m["role"] == "tool"]
    assert results[0] == '{"hits": 1}'
    assert "ValueError: boom" in results[1]
    assert results[3].startswith("Not run")
    requested = [c["id"] for m in messages if m["role"] == "assistant" for c in m["tool_calls"]]
    assert requested == [m["tool_call_id"] for m in messages if m["role"] == "tool"]
