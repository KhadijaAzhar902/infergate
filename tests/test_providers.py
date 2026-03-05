import json

import httpx
import pytest

from infergate.errors import ProviderError, UpstreamRejected
from infergate.providers.anthropic import AnthropicProvider
from infergate.providers.mock import MockProvider
from infergate.providers.openai_compat import OpenAICompatProvider
from infergate.schemas import ChatRequest

pytestmark = pytest.mark.anyio

REQ = ChatRequest(
    model="smart",
    messages=[
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello there"},
    ],
    temperature=1.5,
    max_tokens=50,
)


def oai(handler):
    return OpenAICompatProvider(
        "up", "http://up/v1", "sk-test", transport=httpx.MockTransport(handler)
    )


def sse(*events: tuple[str | None, dict | str]) -> bytes:
    out = ""
    for ev, data in events:
        out += (
            (f"event: {ev}\n" if ev else "")
            + "data: "
            + (data if isinstance(data, str) else json.dumps(data))
            + "\n\n"
        )
    return out.encode()


async def test_openai_chat_rewrites_model_and_sends_key():
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        seen["path"] = request.url.path
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}], "usage": {}})

    out = await oai(handler).chat("gpt-real", REQ)
    assert seen["path"] == "/v1/chat/completions" and seen["auth"] == "Bearer sk-test"
    assert seen["body"]["model"] == "gpt-real" and seen["body"]["stream"] is False
    assert out["choices"][0]["message"]["content"] == "hi"


@pytest.mark.parametrize("status", [429, 500, 503, 401])
async def test_openai_retryable_statuses(status):
    p = oai(lambda r: httpx.Response(status, text="nope"))
    with pytest.raises(ProviderError) as e:
        await p.chat("m", REQ)
    assert e.value.retryable and e.value.upstream_status == status


async def test_openai_400_is_not_retryable():
    p = oai(lambda r: httpx.Response(400, text="bad prompt"))
    with pytest.raises(UpstreamRejected) as e:
        await p.chat("m", REQ)
    assert not e.value.retryable and e.value.status == 400


async def test_openai_malformed_and_transport_errors():
    with pytest.raises(ProviderError, match="malformed"):
        await oai(lambda r: httpx.Response(200, json={"oops": 1})).chat("m", REQ)

    def boom(request):
        raise httpx.ConnectError("down")

    with pytest.raises(ProviderError, match="connection failed"):
        await oai(boom).chat("m", REQ)

    def slow(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ProviderError, match="timed out"):
        await oai(slow).chat("m", REQ)


async def test_openai_stream_parses_sse_until_done():
    body = sse(
        (None, {"choices": [{"delta": {"content": "a"}}]}),
        (
            None,
            {
                "choices": [{"delta": {"content": "b"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            },
        ),
        (None, "[DONE]"),
    )
    p = oai(
        lambda r: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )
    chunks = [c async for c in p.stream("m", REQ)]
    assert [c["choices"][0]["delta"]["content"] for c in chunks] == ["a", "b"]
    assert chunks[-1]["usage"]["completion_tokens"] == 2


async def test_openai_stream_error_status_and_bad_json():
    with pytest.raises(ProviderError):
        [c async for c in oai(lambda r: httpx.Response(503, text="x")).stream("m", REQ)]
    bad = oai(lambda r: httpx.Response(200, content=b"data: {not json\n\n"))
    with pytest.raises(ProviderError, match="invalid JSON"):
        [c async for c in bad.stream("m", REQ)]


def anth(handler):
    return AnthropicProvider("claude", "http://anth", "k", transport=httpx.MockTransport(handler))


async def test_anthropic_translation_and_response():
    seen = {}

    def handler(request):
        seen["h"], seen["b"] = request.headers, json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "content": [{"type": "text", "text": "Hello "}, {"type": "text", "text": "world"}],
                "stop_reason": "max_tokens",
                "usage": {"input_tokens": 11, "output_tokens": 7},
            },
        )

    out = await anth(handler).chat("claude-x", REQ)
    assert seen["h"]["x-api-key"] == "k" and seen["h"]["anthropic-version"]
    assert seen["b"]["system"] == "be brief" and seen["b"]["messages"] == [
        {"role": "user", "content": "hello there"}
    ]
    assert seen["b"]["temperature"] == 1.0 and seen["b"]["max_tokens"] == 50
    assert out["choices"][0]["message"]["content"] == "Hello world"
    assert out["choices"][0]["finish_reason"] == "length"
    assert out["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


async def test_anthropic_stream_translation():
    body = sse(
        ("message_start", {"message": {"usage": {"input_tokens": 9}}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": "Hi"}}),
        ("content_block_delta", {"delta": {"type": "text_delta", "text": " there"}}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}}),
        ("message_stop", {}),
    )
    chunks = [c async for c in anth(lambda r: httpx.Response(200, content=body)).stream("c", REQ)]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text == "Hi there"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["total_tokens"] == 13


async def test_anthropic_errors():
    with pytest.raises(ProviderError, match="malformed"):
        await anth(lambda r: httpx.Response(200, json={"content": []})).chat("c", REQ)
    with pytest.raises(ProviderError):
        await anth(lambda r: httpx.Response(529, text="overloaded")).chat("c", REQ)
    err = sse(("error", {"error": {"message": "boom"}}))
    with pytest.raises(ProviderError, match="boom"):
        [c async for c in anth(lambda r: httpx.Response(200, content=err)).stream("c", REQ)]


async def test_mock_provider_chat_stream_and_chaos():
    m = MockProvider("m", latency_ms=0, seed=1)
    out = await m.chat("x", REQ)
    assert (
        "hello there" in out["choices"][0]["message"]["content"]
        and out["usage"]["prompt_tokens"] > 0
    )
    chunks = [c async for c in m.stream("x", REQ)]
    assert (
        "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        .strip()
        .endswith("hello there")
    )
    assert chunks[-1]["usage"]["completion_tokens"] > 0
    m.set_chaos(failure_rate=1.0)
    with pytest.raises(ProviderError):
        await m.chat("x", REQ)
    m.set_chaos(failure_rate=7, latency_ms=-5)
    assert m.failure_rate == 1.0 and m.latency_ms == 0
