import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from llmstxt_core.llm import (
    DispatchFailure,
    DispatchSuccess,
    LLMClient,
    LLMRequest,
    extract_json_text,
)

REQUEST = LLMRequest(
    model="m",
    system="sys",
    user="user",
    schema_name="descriptions",
    response_schema={"type": "object", "properties": {}},
    reasoning_effort="high",
)


def _chat_response(content: str, *, cost: float | None = None) -> httpx.Response:
    usage: dict[str, Any] = {"prompt_tokens": 100, "completion_tokens": 20}
    if cost is not None:
        usage["cost"] = cost
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}], "usage": usage},
    )


@respx.mock
async def test_dispatch_structured_success():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}', cost=0.00012)
    )
    client = LLMClient("https://llm.test", "key")
    result = await client.dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.content == '{"descriptions": []}'
    assert result.input_tokens == 100
    assert result.output_tokens == 20
    assert result.provider_cost_micros == 120
    assert result.response_mode == "structured"
    assert route.call_count == 1


@respx.mock
async def test_dispatch_structured_payload_uses_json_schema():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    sent = json.loads(route.calls[0].request.content)
    schema = sent["response_format"]["json_schema"]
    assert sent["response_format"]["type"] == "json_schema"
    assert schema["name"] == "descriptions"
    assert schema["strict"] is True
    assert schema["schema"] == REQUEST.response_schema


@respx.mock
async def test_dispatch_prompt_json_builds_schema_prompt():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="prompt_json", include_reasoning_effort=False
    )
    assert isinstance(result, DispatchSuccess)
    assert result.response_mode == "prompt_json"
    sent = json.loads(route.calls[0].request.content)
    assert "response_format" not in sent
    assert "Return only JSON matching this schema:" in sent["messages"][1]["content"]
    assert "reasoning_effort" not in sent


@respx.mock
async def test_dispatch_sends_max_tokens_when_set():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    await LLMClient("https://llm.test", "key").dispatch(
        replace(REQUEST, max_output_tokens=1200),
        mode="structured",
        include_reasoning_effort=True,
    )
    assert json.loads(route.calls[0].request.content)["max_tokens"] == 1200


@respx.mock
async def test_dispatch_omits_max_tokens_when_none():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert "max_tokens" not in json.loads(route.calls[0].request.content)


@respx.mock
async def test_dispatch_includes_reasoning_effort_when_flagged():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert json.loads(route.calls[0].request.content)["reasoning_effort"] == "high"


@respx.mock
async def test_dispatch_omits_reasoning_effort_when_not_flagged():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=False
    )
    assert "reasoning_effort" not in json.loads(route.calls[0].request.content)


@respx.mock
async def test_dispatch_unsupported_optional_parameter():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(400, json={"error": "response_format unsupported"})
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert result == DispatchFailure(
        error_kind="unsupported_parameter",
        retryable=True,
        billable=False,
        input_tokens=None,
        output_tokens=None,
        provider_cost_micros=None,
        latency_ms=result.latency_ms,
        response_mode="structured",
    )
    assert route.call_count == 1


@respx.mock
async def test_dispatch_reasoning_effort_rejection_is_unsupported_parameter():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "reasoning_effort is not a known field"}}
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "unsupported_parameter"
    assert result.retryable is True
    assert result.billable is False


@respx.mock
async def test_dispatch_generic_400_is_configuration():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(400, json={"error": "malformed messages array"})
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "configuration"
    assert result.retryable is False
    assert result.billable is False


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (401, "authentication", False),
        (403, "authentication", False),
        (408, "transport_timeout", True),
        (429, "rate_limited", True),
        (503, "provider_unavailable", True),
    ],
)
@respx.mock
async def test_dispatch_normalizes_status(status, kind, retryable):
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(status, text="failed")
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=False
    )
    assert isinstance(result, DispatchFailure)
    assert (result.error_kind, result.retryable) == (kind, retryable)
    assert result.billable is False


@respx.mock
async def test_dispatch_makes_exactly_one_request_on_failure():
    route = respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(503, text="down")
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert route.call_count == 1


@respx.mock
async def test_dispatch_timeout_is_retryable():
    respx.post("https://llm.test/chat/completions").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "transport_timeout"
    assert result.retryable is True
    assert result.billable is False


@respx.mock
async def test_dispatch_connect_error_is_provider_unavailable():
    respx.post("https://llm.test/chat/completions").mock(
        side_effect=httpx.ConnectError("boom")
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "provider_unavailable"
    assert result.retryable is True
    assert result.billable is False


MALFORMED_BODIES = [
    {},
    {"choices": []},
    {"choices": [{"message": {}}]},
    {"choices": [{"message": {"content": None}}]},
    {"choices": [{"message": {"content": 42}}]},
    {"choices": [{"message": {"content": {"nested": True}}}]},
]


@respx.mock
@pytest.mark.parametrize("body", MALFORMED_BODIES)
async def test_dispatch_malformed_success_body_is_billable_invalid(body):
    payload = {**body, "usage": {"prompt_tokens": 100, "completion_tokens": 20}}
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, json=payload)
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "invalid_response"
    assert result.retryable is True
    assert result.billable is True
    assert result.input_tokens == 100
    assert result.output_tokens == 20


@respx.mock
async def test_dispatch_non_object_body_is_invalid():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, json=[])
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "invalid_response"
    assert result.billable is True
    assert result.input_tokens is None


@respx.mock
async def test_dispatch_non_json_body_is_invalid():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, text="<html>gateway error</html>")
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "invalid_response"
    assert result.billable is True


@respx.mock
async def test_dispatch_missing_usage_yields_none_tokens():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            200, json={"choices": [{"message": {"content": "{}"}}]}
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.input_tokens is None
    assert result.output_tokens is None
    assert result.provider_cost_micros is None


@respx.mock
async def test_dispatch_provider_cost_absent_yields_none_cost():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response('{"descriptions": []}')
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.input_tokens == 100
    assert result.provider_cost_micros is None


@respx.mock
async def test_dispatch_converts_provider_cost_to_micros():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response("{}", cost=0.00012)
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.provider_cost_micros == 120


@respx.mock
@pytest.mark.parametrize(
    "cost",
    [
        {"amount": 1},
        [0.1],
        True,
        "abc",
        "",
        "1,2",
        float("inf"),
        float("-inf"),
        "inf",
        "1e1000000",
    ],
)
async def test_dispatch_malformed_cost_yields_none_without_failing(cost):
    # Serialize by hand so the infinity cases land as bare Infinity tokens, which
    # httpx's strict encoder would otherwise refuse to emit.
    body = json.dumps(
        {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": cost},
        }
    )
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, content=body)
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.provider_cost_micros is None
    assert result.input_tokens == 100


@respx.mock
async def test_dispatch_numeric_string_cost_converts_to_micros():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"cost": "0.00012"},
            },
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.provider_cost_micros == 120


@respx.mock
async def test_dispatch_structured_param_names_optional_parameter_is_unsupported():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "This parameter is unsupported",
                    "param": "response_format",
                }
            },
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "unsupported_parameter"
    assert result.retryable is True


@respx.mock
async def test_dispatch_error_code_unknown_parameter_is_unsupported():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "bad request", "code": "unknown_parameter"}}
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "unsupported_parameter"


@respx.mock
async def test_dispatch_schema_validation_mentioning_response_format_is_configuration():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400,
            json={"error": {"message": "invalid schema for response_format: missing type"}},
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "configuration"
    assert result.retryable is False


@pytest.mark.parametrize("base_url", ["", "ftp://llm.test", "not-a-url"])
async def test_dispatch_bad_scheme_base_url_is_configuration(base_url):
    result = await LLMClient(base_url, "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "configuration"
    assert result.retryable is False
    assert result.billable is False


async def test_dispatch_malformed_port_base_url_is_configuration():
    result = await LLMClient("http://llm.test:notaport", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "configuration"
    assert result.retryable is False
    assert result.billable is False


@respx.mock
async def test_dispatch_returns_raw_content_without_cleaning():
    raw = '<think>reasoning</think>{"descriptions": []}'
    respx.post("https://llm.test/chat/completions").mock(
        return_value=_chat_response(raw)
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchSuccess)
    assert result.content == raw


def test_extract_json_text_passes_through_valid_json():
    assert extract_json_text('{"a": 1}') == '{"a": 1}'


def test_extract_json_text_strips_think_block():
    assert extract_json_text('<think>weighing</think>{"a": 1}') == '{"a": 1}'


def test_extract_json_text_strips_code_fence():
    assert extract_json_text('```json\n{"a": 1}\n```') == '{"a": 1}'


def test_extract_json_text_slices_trailing_prose():
    content = '<think>reasoning</think>\nHere is the result:\n{"a": 1}\nHope that helps.'
    assert json.loads(extract_json_text(content)) == {"a": 1}


def test_extract_json_text_returns_text_when_no_object():
    assert extract_json_text("<think>only reasoning</think> nope") == "nope"


def test_extract_json_text_keeps_reasoning_marker_inside_string_value():
    payload = '{"note": "<think>ignore me</think> done", "a": 1}'
    assert extract_json_text(payload) == payload


def test_extract_json_text_skips_stray_leading_brace():
    content = "Use { and } sparingly.\n{\"a\": 1}"
    assert json.loads(extract_json_text(content)) == {"a": 1}


def test_extract_json_text_strips_wrapper_then_skips_stray_brace():
    content = "<think>maybe { here</think>\nAnswer { look:\n{\"a\": 1}\ndone"
    assert json.loads(extract_json_text(content)) == {"a": 1}


@respx.mock
async def test_dispatch_length_finish_reason_is_billable_token_limit():
    body = {
        "choices": [{"message": {"content": "partial answer"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 1200},
    }
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(200, json=body)
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "token_limit"
    assert result.retryable is False
    assert result.billable is True
    assert result.input_tokens == 100
    assert result.output_tokens == 1200


@respx.mock
async def test_dispatch_context_overflow_400_is_token_limit():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "This model's maximum context length is 8192 tokens",
                    "code": "context_length_exceeded",
                }
            },
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "token_limit"
    assert result.retryable is False
    assert result.billable is False


@respx.mock
async def test_dispatch_context_overflow_message_only_is_token_limit():
    respx.post("https://llm.test/chat/completions").mock(
        return_value=httpx.Response(
            400, json={"error": "prompt exceeds the maximum context length for this model"}
        )
    )
    result = await LLMClient("https://llm.test", "key").dispatch(
        REQUEST, mode="structured", include_reasoning_effort=True
    )
    assert isinstance(result, DispatchFailure)
    assert result.error_kind == "token_limit"
    assert result.retryable is False
