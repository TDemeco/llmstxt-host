"""Thin client for any OpenAI-compatible chat endpoint.

The provider used is determined in the config (base URL + model).
Every failure mode surfaces as LLMError so callers have exactly
one thing to degrade on for transport errors, HTTP error statuses,
unparseable bodies, and output that does not match the declared shape.
"""
import json
import re
import time
from dataclasses import dataclass
from typing import TypedDict, cast

import httpx

type Json = str | int | float | bool | None | list[Json] | dict[str, Json]
type JsonObject = dict[str, Json]


class Schema(TypedDict, total=False):
    # Maps each response key to the Python type it must hold. "required"
    # checks top-level keys, "item_shape" checks the fields of every object
    # in a list.
    required: dict[str, type]
    item_shape: dict[str, dict[str, type]]


class LLMError(Exception):
    """The only exception type this module raises."""


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int
    latency_ms: int


_COERCE_SUFFIX = "\n\nReturn ONLY valid JSON matching the schema."

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_CODE_FENCE = re.compile(r"^```[^\n]*\n?|\n?```\s*$")


def _strip_to_json(content: str) -> object:
    # Some endpoints prepend reasoning markup or wrap output in code fences.
    text = _CODE_FENCE.sub("", _THINK_BLOCK.sub("", content)).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start == -1:
            raise
        return json.JSONDecoder().raw_decode(text, start)[0]


def _is_type(value: object, typ: type) -> bool:
    # bool is a subclass of int, so isinstance(True, int) is True. We don't want
    # to accept bools where ints are expected, so we special-case that.
    if typ is int and isinstance(value, bool):
        return False
    return isinstance(value, typ)


def _check(data: JsonObject, schema: Schema) -> None:
    for key, typ in schema.get("required", {}).items():
        if key not in data or not _is_type(data[key], typ):
            raise LLMError(f"Missing or mistyped key: {key}")
    for key, shape in schema.get("item_shape", {}).items():
        # By convention callers pair every item_shape key with a "required"
        # entry typed as list, so the values here are lists of objects to check.
        # Types don't enforce that pairing, hence the cast.
        for item in cast(list[Json], data.get(key, [])):
            if not isinstance(item, dict):
                raise LLMError(f"Non-object item in {key}")
            for sub, styp in shape.items():
                if not _is_type(item.get(sub), styp):
                    raise LLMError(f"Item in {key} missing or mistyped {sub}")


class LLMClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0) -> None:
        # Trailing slash + relative request path: httpx drops the base path
        # ("/api/v1") when the request path starts with "/"
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def complete_json(
        self, model: str, system: str, user: str, schema: Schema,
        *, reasoning_effort: str | None = None,
    ) -> tuple[JsonObject, Usage]:
        prompt = user
        json_mode = True
        effort = reasoning_effort
        last_error = ""
        for _ in range(3):
            payload: JsonObject = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            if effort is not None:
                payload["reasoning_effort"] = effort
            started = time.monotonic()
            try:
                resp = await self._http.post("chat/completions", json=payload)
                if resp.status_code == 400 and (json_mode or effort is not None):
                    # An endpoint that rejects response_format or reasoning_effort
                    # gets one clean retry without either: drop both, coerce JSON
                    # through the prompt suffix instead.
                    json_mode = False
                    effort = None
                    prompt = user + _COERCE_SUFFIX
                    continue
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                last_error = f"Request failed: {exc}"
                continue
            latency = int((time.monotonic() - started) * 1000)
            try:
                body = resp.json()
                usage_block = body.get("usage") or {}
                usage = Usage(
                    input_tokens=usage_block.get("prompt_tokens", 0),
                    output_tokens=usage_block.get("completion_tokens", 0),
                    latency_ms=latency,
                )
                content = body["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                last_error = f"Malformed response body: {exc}"
                continue
            if not isinstance(content, str):
                last_error = "Response content was not a string"
                continue
            try:
                data = _strip_to_json(content)
                if not isinstance(data, dict):
                    raise LLMError("Model output was not a JSON object")
                _check(data, schema)
                return data, usage
            except (json.JSONDecodeError, LLMError) as exc:
                last_error = str(exc)
                prompt = user + _COERCE_SUFFIX
        raise LLMError(f"Failed after bounded attempts: {last_error}")
