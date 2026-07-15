import json

import httpx
import pytest
import respx

from llmstxt_core.llm import LLMClient, LLMError

SCHEMA = {
    "required": {"descriptions": list},
    "item_shape": {"descriptions": {"url": str, "description": str}},
}
OK_ITEM = {"url": "https://a", "description": "fine"}


def _chat_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
    )


@respx.mock
async def test_happy_path_json_mode():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(json.dumps({"descriptions": [OK_ITEM]}))
    )
    client = LLMClient("https://llm.test", "key")
    data, usage = await client.complete_json("m", "sys", "user", SCHEMA)
    assert data == {"descriptions": [OK_ITEM]}
    assert usage.input_tokens == 100


@respx.mock
async def test_malformed_then_retry_succeeds():
    route = respx.post("https://llm.test/chat/completions")
    route.side_effect = [
        _chat_response("not json at all"),
        _chat_response(json.dumps({"descriptions": [OK_ITEM]})),
    ]
    client = LLMClient("https://llm.test", "key")
    data, _ = await client.complete_json("m", "sys", "user", SCHEMA)
    assert data == {"descriptions": [OK_ITEM]}
    assert route.call_count == 2


@respx.mock
async def test_bad_item_shape_raises():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(json.dumps({"descriptions": ["a bare string"]}))
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", SCHEMA)


@respx.mock
async def test_garbage_body_raises_llmerror():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, text="<html>gateway error</html>")
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", SCHEMA)


@respx.mock
async def test_transport_errors_consume_attempts_then_raise():
    route = respx.post("https://llm.test/chat/completions").mock(
        side_effect=httpx.ConnectError("boom")
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", SCHEMA)
    assert route.call_count == 3


@respx.mock
async def test_error_status_consumes_attempts_then_raises():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(500, text="upstream is down")
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", SCHEMA)
    assert route.call_count == 3


@respx.mock
async def test_json_mode_rejected_falls_back_to_coercion():
    route = respx.post("https://llm.test/chat/completions")
    route.side_effect = [
        httpx.Response(400, json={"error": "response_format unsupported"}),
        _chat_response(json.dumps({"descriptions": [OK_ITEM]})),
    ]
    client = LLMClient("https://llm.test", "key")
    data, _ = await client.complete_json("m", "sys", "user", SCHEMA)
    assert data == {"descriptions": [OK_ITEM]}
    # First attempt asks for native JSON mode, then the retry drops it and coerces
    # via the prompt suffix instead
    assert b"response_format" in route.calls[0].request.content
    assert b"response_format" not in route.calls[1].request.content
    assert "Return ONLY valid JSON" in route.calls[1].request.content.decode()


MALFORMED_RESPONSES = [
    [],
    {"choices": [{"message": {"content": None}}]},
    {"choices": [{"message": {"content": 42}}]},
    {"choices": [{"message": {"content": {"nested": True}}}]},
    {"choices": [{"message": {"content": "42"}}]},
    {"choices": [{"message": {"content": '["descriptions"]'}}]},
]


@respx.mock
@pytest.mark.parametrize("body", MALFORMED_RESPONSES)
async def test_malformed_responses_consume_attempts_then_raise(body):
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, json=body)
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", SCHEMA)
    assert route.call_count == 3


@respx.mock
async def test_null_usage_degrades_to_zero():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"descriptions": [OK_ITEM]})}}
                ],
                "usage": None,
            },
        )
    )
    client = LLMClient("https://llm.test", "key")
    data, usage = await client.complete_json("m", "sys", "user", SCHEMA)
    assert data == {"descriptions": [OK_ITEM]}
    assert usage.input_tokens == 0
    assert usage.output_tokens == 0


INT_SCHEMA = {"required": {"count": int}}
BOOL_ITEM_SCHEMA = {
    "required": {"items": list},
    "item_shape": {"items": {"n": int}},
}


@respx.mock
async def test_boolean_rejected_for_int_field():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(json.dumps({"count": True}))
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", INT_SCHEMA)
    assert route.call_count == 3


@respx.mock
async def test_boolean_rejected_in_item_shape():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(json.dumps({"items": [{"n": False}]}))
    )
    client = LLMClient("https://llm.test", "key")
    with pytest.raises(LLMError):
        await client.complete_json("m", "sys", "user", BOOL_ITEM_SCHEMA)
    assert route.call_count == 3


@respx.mock
async def test_integer_accepted_for_int_field():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(json.dumps({"count": 5}))
    )
    client = LLMClient("https://llm.test", "key")
    data, _ = await client.complete_json("m", "sys", "user", INT_SCHEMA)
    assert data == {"count": 5}
