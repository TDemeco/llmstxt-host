"""Thin client for any OpenAI-compatible chat endpoint.

The provider used is determined in the config (base URL + model).
Every failure mode surfaces as LLMError so callers have exactly
one thing to degrade on for transport errors, HTTP error statuses,
unparseable bodies, and output that does not match the declared shape.
"""
import json
import time
from dataclasses import dataclass

import httpx


class LLMError(Exception):
    """The only exception type this module raises."""


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int
    latency_ms: int


_COERCE_SUFFIX = "\n\nReturn ONLY valid JSON matching the schema."


def _is_type(value: object, typ: type) -> bool:
    # bool is a subclass of int, so isinstance(True, int) is True. We don't want
    # to accept bools where ints are expected, so we special-case that.
    if typ is int and isinstance(value, bool):
        return False
    return isinstance(value, typ)


def _check(data: dict, schema: dict) -> None:
    for key, typ in schema.get("required", {}).items():
        if key not in data or not _is_type(data[key], typ):
            raise LLMError(f"Missing or mistyped key: {key}")
    for key, shape in schema.get("item_shape", {}).items():
        for item in data.get(key, []):
            if not isinstance(item, dict):
                raise LLMError(f"Non-object item in {key}")
            for sub, styp in shape.items():
                if not _is_type(item.get(sub), styp):
                    raise LLMError(f"Item in {key} missing or mistyped {sub}")


class LLMClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0):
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
        self, model: str, system: str, user: str, schema: dict
    ) -> tuple[dict, Usage]:
        prompt = user
        json_mode = True
        last_error = ""
        for _ in range(3):
            payload: dict = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            started = time.monotonic()
            try:
                resp = await self._http.post("chat/completions", json=payload)
                if resp.status_code == 400 and json_mode:
                    # The LLM endpoint rejects response_format so we coerce via prompt instead
                    json_mode = False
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
                data = json.loads(content)
                if not isinstance(data, dict):
                    raise LLMError("Model output was not a JSON object")
                _check(data, schema)
                return data, usage
            except (json.JSONDecodeError, LLMError) as exc:
                last_error = str(exc)
                prompt = user + _COERCE_SUFFIX
        raise LLMError(f"Failed after bounded attempts: {last_error}")
