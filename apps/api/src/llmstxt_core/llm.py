"""Single dispatch client for any OpenAI compatible chat endpoint.

One call to dispatch() sends exactly one HTTP request and returns a
discriminated result. Success carries the raw model text plus usage and
cost. Failure carries a normalized error kind the caller uses to decide
retries and budget. Parsing and schema validation happen later, once the
call has a durable row, so this layer only touches the wire.
"""
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

ResponseMode = Literal["structured", "prompt_json"]
ErrorKind = Literal[
    "configuration", "authentication", "rate_limited",
    "provider_unavailable", "transport_timeout",
    "unsupported_parameter", "invalid_response", "token_limit",
]


@dataclass(frozen=True)
class LLMRequest:
    model: str
    system: str
    user: str
    schema_name: str
    response_schema: dict[str, Any]
    reasoning_effort: str | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class DispatchSuccess:
    content: str
    input_tokens: int | None
    output_tokens: int | None
    provider_cost_micros: int | None
    latency_ms: int
    response_mode: ResponseMode


@dataclass(frozen=True)
class DispatchFailure:
    error_kind: ErrorKind
    retryable: bool
    billable: bool
    input_tokens: int | None
    output_tokens: int | None
    provider_cost_micros: int | None
    latency_ms: int
    response_mode: ResponseMode


DispatchResult = DispatchSuccess | DispatchFailure


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_CODE_FENCE = re.compile(r"^```[^\n]*\n?|\n?```\s*$")

# A 400 naming one of these optional parameters is a capability gap, not a
# broken request, so the caller can drop them and try prompt constrained JSON.
_OPTIONAL_PARAM_MARKERS = ("response_format", "reasoning_effort", "json_schema")

# Wording that marks a parameter as not accepted, as opposed to a schema
# validation complaint that only happens to mention one of the markers.
_UNSUPPORTED_WORDS = ("unsupported", "unknown", "not supported", "not a known")

# A 400 that says the prompt is too long for the model. This is a token limit,
# not a broken request, so it gets its own kind rather than plain configuration.
_CONTEXT_OVERFLOW_MARKER = "context length"
_CONTEXT_OVERFLOW_CODE = "context_length"


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    return True


def _first_json_object(text: str) -> str:
    # Prose can contain a stray brace before the real object, so try each brace
    # in turn until one decodes rather than giving up at the first.
    start = text.find("{")
    while start != -1:
        try:
            _, end = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return text[start:end]
    return text


def extract_json_text(content: str) -> str:
    """Return the JSON slice from model output, tolerating wrappers and prose.

    Valid JSON is returned untouched even when its string values contain
    reasoning markers. Only output that does not parse whole gets its <think>
    blocks and code fences stripped, then scanned for the first JSON object.
    """
    trimmed = content.strip()
    if _parses(trimmed):
        return trimmed
    text = _CODE_FENCE.sub("", _THINK_BLOCK.sub("", trimmed)).strip()
    return _first_json_object(text)


def _payload(
    request: LLMRequest,
    mode: ResponseMode,
    include_reasoning_effort: bool,
) -> dict[str, Any]:
    user = request.user
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": [
            {"role": "system", "content": request.system},
            {"role": "user", "content": user},
        ],
    }
    if mode == "structured":
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": request.schema_name,
                "strict": True,
                "schema": request.response_schema,
            },
        }
    else:
        payload["messages"][1]["content"] = (
            user + "\n\nReturn only JSON matching this schema:\n"
            + json.dumps(request.response_schema, sort_keys=True)
        )
    if request.max_output_tokens is not None:
        payload["max_tokens"] = request.max_output_tokens
    if include_reasoning_effort and request.reasoning_effort is not None:
        payload["reasoning_effort"] = request.reasoning_effort
    return payload


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _failure(
    error_kind: ErrorKind,
    *,
    retryable: bool,
    mode: ResponseMode,
    latency_ms: int,
    billable: bool = False,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    provider_cost_micros: int | None = None,
) -> DispatchFailure:
    return DispatchFailure(
        error_kind=error_kind,
        retryable=retryable,
        billable=billable,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        provider_cost_micros=provider_cost_micros,
        latency_ms=latency_ms,
        response_mode=mode,
    )


def _error_fields(response: httpx.Response) -> tuple[str, str | None, str | None]:
    # Providers put the reason in an "error" string, an {"error": {...}} object,
    # or the raw body. Return message plus the structured param and code when the
    # object carries them, all lowercased so keyword checks stay simple.
    try:
        body = response.json()
    except ValueError:
        return response.text.lower(), None, None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, str):
            return error.lower(), None, None
        if isinstance(error, dict):
            message = error.get("message")
            param = error.get("param")
            code = error.get("code")
            return (
                message.lower() if isinstance(message, str) else "",
                param.lower() if isinstance(param, str) else None,
                code.lower() if isinstance(code, str) else None,
            )
    return response.text.lower(), None, None


def _is_unsupported_parameter(message: str, param: str | None, code: str | None) -> bool:
    # Trust the structured fields first: a param naming an optional parameter, or
    # a code that says unsupported or unknown, is a capability gap the caller can
    # retry without it. The message marker is only a fallback for providers that
    # send no structured fields, and it must sit next to unsupported wording so a
    # schema validation error that merely mentions response_format stays terminal.
    if param is not None and any(marker in param for marker in _OPTIONAL_PARAM_MARKERS):
        return True
    if code is not None and any(word in code for word in _UNSUPPORTED_WORDS):
        return True
    if param is None and code is None:
        return any(marker in message for marker in _OPTIONAL_PARAM_MARKERS) and any(
            word in message for word in _UNSUPPORTED_WORDS
        )
    return False


def _is_context_overflow(message: str, code: str | None) -> bool:
    # A prompt that overruns the model's window. The code field is the reliable
    # signal, the message marker is the fallback for providers that send none.
    if code is not None and _CONTEXT_OVERFLOW_CODE in code:
        return True
    return _CONTEXT_OVERFLOW_MARKER in message


def _classify_status(
    response: httpx.Response, mode: ResponseMode, latency_ms: int
) -> DispatchFailure:
    status = response.status_code
    if status == 400:
        message, param, code = _error_fields(response)
        if _is_unsupported_parameter(message, param, code):
            return _failure(
                "unsupported_parameter", retryable=True, mode=mode, latency_ms=latency_ms
            )
        if _is_context_overflow(message, code):
            # The input alone is too big, so a retry sends the same oversized
            # prompt. Terminal, and not billable since nothing was generated.
            return _failure("token_limit", retryable=False, mode=mode, latency_ms=latency_ms)
        return _failure("configuration", retryable=False, mode=mode, latency_ms=latency_ms)
    if status in (401, 403):
        return _failure("authentication", retryable=False, mode=mode, latency_ms=latency_ms)
    if status == 408:
        return _failure("transport_timeout", retryable=True, mode=mode, latency_ms=latency_ms)
    if status == 429:
        return _failure("rate_limited", retryable=True, mode=mode, latency_ms=latency_ms)
    if status >= 500:
        return _failure(
            "provider_unavailable", retryable=True, mode=mode, latency_ms=latency_ms
        )
    return _failure("configuration", retryable=False, mode=mode, latency_ms=latency_ms)


def _cost_micros(cost: Any) -> int | None:
    # Accept only plain numbers or numeric strings. A bool is an int subclass we
    # do not want, and an object, list, or garbage string must not crash the
    # dispatch, so anything unconvertible yields no cost rather than raising.
    if isinstance(cost, bool) or not isinstance(cost, (int, float, str)):
        return None
    try:
        amount = Decimal(str(cost))
    except (InvalidOperation, ValueError):
        return None
    # Infinity survives Decimal but blows up round, and bare Infinity can arrive
    # from a lenient JSON parser, so treat non finite values as no cost too.
    if not amount.is_finite():
        return None
    try:
        return round(amount * 1_000_000)
    except (ArithmeticError, ValueError):
        return None


def _usage(body: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None, None, None
    input_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")
    return (
        input_tokens if isinstance(input_tokens, int) else None,
        output_tokens if isinstance(output_tokens, int) else None,
        _cost_micros(usage.get("cost")),
    )


def _parse_success(body: Any, mode: ResponseMode, latency_ms: int) -> DispatchResult:
    # A 200 with an unreadable envelope still cost the provider work, so it is a
    # billable invalid response the caller may retry once.
    if not isinstance(body, dict):
        return _failure(
            "invalid_response",
            retryable=True,
            mode=mode,
            latency_ms=latency_ms,
            billable=True,
        )
    input_tokens, output_tokens, cost_micros = _usage(body)
    choices = body.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    message = choice.get("message") if isinstance(choice, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if finish_reason == "length":
        # The provider hit the output ceiling and cut the answer off. It billed
        # for the work, but a rerun truncates identically, so this is a billable
        # failure the caller must not retry.
        return _failure(
            "token_limit",
            retryable=False,
            mode=mode,
            latency_ms=latency_ms,
            billable=True,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            provider_cost_micros=cost_micros,
        )
    if not isinstance(content, str):
        return _failure(
            "invalid_response",
            retryable=True,
            mode=mode,
            latency_ms=latency_ms,
            billable=True,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            provider_cost_micros=cost_micros,
        )
    return DispatchSuccess(
        content=content,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        provider_cost_micros=cost_micros,
        latency_ms=latency_ms,
        response_mode=mode,
    )


class LLMClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0) -> None:
        # Build the absolute endpoint as a plain string so a malformed base URL
        # surfaces as a configuration failure inside dispatch, not an exception
        # at construction. httpx parses the URL only when the request is sent.
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def dispatch(
        self,
        request: LLMRequest,
        *,
        mode: ResponseMode,
        include_reasoning_effort: bool,
    ) -> DispatchResult:
        payload = _payload(request, mode, include_reasoning_effort)
        started = time.monotonic()
        try:
            response = await self._http.post(self._url, json=payload)
        except httpx.TimeoutException:
            return _failure(
                "transport_timeout", retryable=True, mode=mode, latency_ms=_elapsed_ms(started)
            )
        except (httpx.UnsupportedProtocol, httpx.InvalidURL):
            # A base URL that is empty, not using HTTP, or otherwise malformed
            # is a broken configuration, not a provider that might recover on
            # retry.
            return _failure(
                "configuration", retryable=False, mode=mode, latency_ms=_elapsed_ms(started)
            )
        except httpx.HTTPError:
            return _failure(
                "provider_unavailable", retryable=True, mode=mode, latency_ms=_elapsed_ms(started)
            )
        latency_ms = _elapsed_ms(started)
        if response.status_code != 200:
            return _classify_status(response, mode, latency_ms)
        try:
            body = response.json()
        except ValueError:
            return _failure(
                "invalid_response",
                retryable=True,
                mode=mode,
                latency_ms=latency_ms,
                billable=True,
            )
        return _parse_success(body, mode, latency_ms)
