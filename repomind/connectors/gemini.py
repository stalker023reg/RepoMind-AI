"""Gemini client routed through the tokenless Fly.io Sprites Gateway."""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import Callable, Coroutine
from typing import Any

import httpx

from repomind.connectors.gateway import SpritesGatewayClient, SpritesGatewayError
from repomind.core.config import settings
from repomind.core.logging import get_logger

logger = get_logger("gemini_connector")

_CONNECTOR_ID_PATTERN = re.compile(r"\A[A-Za-z0-9_-]{1,200}\Z")
_MODEL_PATTERN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


class GeminiConnectorClient:
    """Call Gemini through Sprites Gateway without exposing connector credentials."""

    def __init__(
        self,
        client: SpritesGatewayClient | None = None,
        *,
        max_retries: int | None = None,
        max_retry_duration_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        request_timeout_seconds: float | None = None,
        random_uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.client = client or SpritesGatewayClient()
        self.max_retries = (
            settings.gemini_max_retries if max_retries is None else max_retries
        )
        self.max_retry_duration_seconds = (
            settings.gemini_retry_max_duration_seconds
            if max_retry_duration_seconds is None
            else max_retry_duration_seconds
        )
        self.max_retry_delay_seconds = (
            settings.gemini_retry_max_delay_seconds
            if max_retry_delay_seconds is None
            else max_retry_delay_seconds
        )
        self.request_timeout_seconds = (
            settings.http_timeout_seconds
            if request_timeout_seconds is None
            else request_timeout_seconds
        )
        self.random_uniform = random_uniform

    @property
    def base_url(self) -> str:
        connector_id = settings.sprites_gemini_connector_id.strip()
        if not _CONNECTOR_ID_PATTERN.fullmatch(connector_id):
            raise SpritesGatewayError(
                "SPRITES_GEMINI_CONNECTOR_ID is required and must be a valid connector ID",
                failure_kind="configuration",
            )
        return f"https://api.sprites.dev/v1/gateway/gemini/{connector_id}"

    @staticmethod
    def _validate_model(model: str) -> str:
        if not _MODEL_PATTERN.fullmatch(model):
            raise SpritesGatewayError(
                "GEMINI_MODEL must be a valid Gemini model name",
                failure_kind="configuration",
            )
        return model

    def _models_to_try(self, requested_model: str | None) -> list[str]:
        primary = self._validate_model(requested_model or settings.gemini_model)
        models = [primary]
        for fallback in settings.fallback_gemini_models:
            candidate = self._validate_model(fallback)
            if candidate not in models:
                models.append(candidate)
        return models

    @staticmethod
    def _retryable(error: SpritesGatewayError) -> bool:
        return error.failure_kind in {"network", "timeout"} or (
            error.status_code in _RETRYABLE_HTTP_STATUSES
        )

    def _retry_delay(
        self, error: SpritesGatewayError, attempt: int
    ) -> float:
        if error.retry_after_seconds is not None:
            return error.retry_after_seconds
        cap = min(self.max_retry_delay_seconds, 0.5 * (2 ** (attempt - 1)))
        return self.random_uniform(cap * 0.5, cap) if cap else 0.0

    async def _post_with_retries(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        model: str,
        deadline: float | None = None,
    ) -> httpx.Response:
        loop = asyncio.get_running_loop()
        request_deadline = deadline or (
            loop.time() + self.max_retry_duration_seconds
        )
        last_error = SpritesGatewayError(
            "Gemini request retry budget exhausted", failure_kind="timeout"
        )

        for attempt in range(self.max_retries + 1):
            remaining = request_deadline - loop.time()
            if remaining <= 0:
                break
            try:
                return await asyncio.wait_for(
                    self.client.post(url, json_data=payload, max_retries=1),
                    timeout=min(self.request_timeout_seconds, remaining),
                )
            except TimeoutError:
                last_error = SpritesGatewayError(
                    "Gemini request timed out", failure_kind="timeout"
                )
            except SpritesGatewayError as exc:
                last_error = exc

            if not self._retryable(last_error) or attempt >= self.max_retries:
                break
            remaining = request_deadline - loop.time()
            delay = self._retry_delay(last_error, attempt + 1)
            if remaining <= 0 or delay >= remaining:
                break
            logger.warning(
                "gemini_request_retry",
                model=model,
                status=last_error.status_code,
                failure_kind=last_error.failure_kind,
                attempt=attempt + 1,
                retry_delay_seconds=round(delay, 3),
            )
            await asyncio.sleep(delay)

        status_suffix = (
            f" (HTTP {last_error.status_code})" if last_error.status_code else ""
        )
        raise SpritesGatewayError(
            f"Gemini request failed after bounded retries{status_suffix}",
            status_code=last_error.status_code,
            failure_kind=last_error.failure_kind,
        ) from None

    @staticmethod
    def _response_data(response: httpx.Response) -> dict[str, Any]:
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError):
            raise SpritesGatewayError(
                "Gemini returned malformed JSON", failure_kind="invalid_response"
            ) from None
        if not isinstance(value, dict):
            raise SpritesGatewayError(
                "Gemini returned an invalid response object",
                failure_kind="invalid_response",
            )
        return value

    @staticmethod
    def _candidate(data: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise SpritesGatewayError(
                "Gemini returned no candidate", failure_kind="invalid_response"
            )
        candidate = candidates[0]
        if not isinstance(candidate, dict):
            raise SpritesGatewayError(
                "Gemini returned an invalid candidate", failure_kind="invalid_response"
            )
        finish_reason = candidate.get("finishReason")
        if finish_reason != "STOP":
            failure_kind = (
                "output_truncated"
                if finish_reason == "MAX_TOKENS"
                else "unexpected_finish_reason"
            )
            raise SpritesGatewayError(
                "Gemini response did not finish normally",
                failure_kind=failure_kind,
            )
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            raise SpritesGatewayError(
                "Gemini returned an empty candidate", failure_kind="invalid_response"
            )
        valid_parts = [part for part in parts if isinstance(part, dict)]
        if not valid_parts:
            raise SpritesGatewayError(
                "Gemini returned an empty candidate", failure_kind="invalid_response"
            )
        return candidate, valid_parts

    @staticmethod
    def _usage_metadata(data: dict[str, Any], finish_reason: str) -> dict[str, int | str]:
        metadata: dict[str, int | str] = {}
        usage = data.get("usageMetadata")
        if isinstance(usage, dict):
            for provider_key, output_key in (
                ("promptTokenCount", "prompt_token_count"),
                ("candidatesTokenCount", "candidate_token_count"),
                ("totalTokenCount", "total_token_count"),
            ):
                value = usage.get(provider_key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    metadata[output_key] = value
        model_version = data.get("modelVersion")
        if isinstance(model_version, str) and model_version:
            metadata["model_version"] = model_version[:128]
        if finish_reason:
            metadata["finish_reason"] = finish_reason[:64]
        return metadata

    async def list_models(self) -> list[dict[str, Any]]:
        """List available models through the configured Sprites Gateway connector."""
        response = await self.client.get(f"{self.base_url}/v1beta/models")
        data = self._response_data(response)
        models = data.get("models", [])
        return [model for model in models if isinstance(model, dict)] if isinstance(models, list) else []

    async def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        response_mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Generate one response with bounded retries and normalized metadata."""
        if len(prompt) > settings.max_diff_chars:
            prompt = prompt[: settings.max_diff_chars] + "\n\n[TRUNCATED DUE TO SIZE LIMIT]"

        effective_temperature = (
            settings.gemini_temperature if temperature is None else temperature
        )
        if not 0.0 <= effective_temperature <= 2.0:
            raise ValueError("Gemini temperature must be between 0 and 2")
        output_limit = (
            settings.gemini_max_output_tokens
            if max_output_tokens is None
            else max_output_tokens
        )
        if not 1 <= output_limit <= 8192:
            raise ValueError("Gemini max_output_tokens must be between 1 and 8192")

        generation_config: dict[str, Any] = {
            "temperature": effective_temperature,
            "maxOutputTokens": output_limit,
        }
        if response_mime_type:
            generation_config["responseMimeType"] = response_mime_type
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if tools:
            payload["tools"] = tools

        base_url = self.base_url
        models = self._models_to_try(model)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.max_retry_duration_seconds
        last_error: SpritesGatewayError | None = None
        for target_model in models:
            url = f"{base_url}/v1beta/models/{target_model}:generateContent"
            try:
                response = await self._post_with_retries(
                    url, payload, model=target_model, deadline=deadline
                )
                data = self._response_data(response)
                candidate, parts = self._candidate(data)
                text_content = "".join(
                    part["text"]
                    for part in parts
                    if isinstance(part.get("text"), str)
                ).strip()
                function_calls = [
                    part["functionCall"]
                    for part in parts
                    if isinstance(part.get("functionCall"), dict)
                ]
                if not text_content and not function_calls:
                    raise SpritesGatewayError(
                        "Gemini returned an empty response", failure_kind="invalid_response"
                    )
                finish_reason = str(candidate.get("finishReason", ""))
                usage_metadata = self._usage_metadata(data, finish_reason)
                model_version = usage_metadata.get("model_version")
                result: dict[str, Any] = {
                    "text": text_content,
                    "function_calls": function_calls,
                    "model_used": model_version or target_model,
                    "http_status": response.status_code,
                    "usage_metadata": usage_metadata,
                }
                if isinstance(model_version, str):
                    result["model_version"] = model_version
                if finish_reason:
                    result["finish_reason"] = finish_reason
                return result
            except SpritesGatewayError as exc:
                last_error = exc
                if not self._retryable(exc):
                    raise
                logger.warning(
                    "gemini_model_failed_after_retry_budget",
                    model=target_model,
                    status=exc.status_code,
                    failure_kind=exc.failure_kind,
                )

        failure_kind = last_error.failure_kind if last_error else "timeout"
        status_suffix = (
            f" (HTTP {last_error.status_code})"
            if last_error is not None and last_error.status_code
            else ""
        )
        raise SpritesGatewayError(
            f"Gemini generation failed for configured models: {failure_kind}{status_suffix}",
            status_code=last_error.status_code if last_error else 0,
            failure_kind=failure_kind,
        ) from None

    async def execute_function_calling_loop(
        self,
        initial_prompt: str,
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any]]],
        system_instruction: str | None = None,
        model: str | None = None,
        max_turns: int = 8,
        max_tool_calls: int = 24,
    ) -> dict[str, Any]:
        """Run bounded read-only discovery tools requested by Gemini."""
        base_url = self.base_url
        models_to_try = self._models_to_try(model)
        last_error: SpritesGatewayError | None = None

        for target_model in models_to_try:
            url = f"{base_url}/v1beta/models/{target_model}:generateContent"
            contents: list[dict[str, Any]] = [
                {"role": "user", "parts": [{"text": initial_prompt}]}
            ]
            tool_calls_executed: list[dict[str, Any]] = []
            final_text = ""
            try:
                for turn in range(1, max_turns + 1):
                    payload: dict[str, Any] = {
                        "contents": contents,
                        "tools": tools,
                        "generationConfig": {
                            "temperature": settings.gemini_temperature,
                            "maxOutputTokens": settings.gemini_max_output_tokens,
                        },
                    }
                    if system_instruction:
                        payload["systemInstruction"] = {
                            "parts": [{"text": system_instruction}]
                        }

                    logger.info(
                        "gemini_loop_turn_started", model=target_model, turn=turn
                    )
                    response = await self._post_with_retries(
                        url, payload, model=target_model
                    )
                    data = self._response_data(response)
                    _, parts = self._candidate(data)
                    fn_calls = [
                        part for part in parts if isinstance(part.get("functionCall"), dict)
                    ]
                    text_parts = [
                        part["text"]
                        for part in parts
                        if isinstance(part.get("text"), str)
                    ]

                    if text_parts:
                        final_text += "".join(text_parts)

                    if not fn_calls:
                        if not final_text.strip():
                            raise SpritesGatewayError(
                                "Gemini function loop returned an empty response",
                                failure_kind="invalid_response",
                            )
                        return {
                            "text": final_text.strip(),
                            "tool_calls_executed": tool_calls_executed,
                            "turns_count": turn,
                            "model_used": target_model,
                        }

                    contents.append({"role": "model", "parts": parts})
                    response_parts: list[dict[str, Any]] = []
                    for fn_part in fn_calls:
                        fn_call = fn_part["functionCall"]
                        fn_name = str(fn_call.get("name", ""))
                        fn_args = fn_call.get("args", {})
                        if not fn_name or not isinstance(fn_args, dict):
                            raise SpritesGatewayError(
                                "Gemini returned a malformed function call",
                                failure_kind="invalid_response",
                            )
                        if len(tool_calls_executed) >= max_tool_calls:
                            response_parts.append(
                                {
                                    "functionResponse": {
                                        "name": fn_name,
                                        "response": {
                                            "error": "Tool call budget exhausted. Synthesize final answer now."
                                        },
                                    }
                                }
                            )
                            continue

                        logger.info("gemini_requested_tool", tool=fn_name)
                        tool_result = await tool_executor(fn_name, fn_args)
                        tool_calls_executed.append(
                            {
                                "turn": turn,
                                "tool": fn_name,
                                "args": fn_args,
                                "result_summary": str(tool_result)[:120],
                            }
                        )
                        response_parts.append(
                            {
                                "functionResponse": {
                                    "name": fn_name,
                                    "response": {"result": tool_result},
                                }
                            }
                        )

                    contents.append({"role": "user", "parts": response_parts})
                    if len(tool_calls_executed) >= max_tool_calls:
                        logger.warning(
                            "gemini_tool_budget_reached", max_tool_calls=max_tool_calls
                        )
                        break

                if not final_text and tool_calls_executed:
                    contents.append(
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        "You have completed your tool inspections. "
                                        "Synthesize your final structured technical conclusions "
                                        "based strictly on observed tool outputs."
                                    )
                                }
                            ],
                        }
                    )
                    synth_payload: dict[str, Any] = {
                        "contents": contents,
                        "generationConfig": {
                            "temperature": settings.gemini_temperature,
                            "maxOutputTokens": settings.gemini_max_output_tokens,
                        },
                    }
                    if system_instruction:
                        synth_payload["systemInstruction"] = {
                            "parts": [{"text": system_instruction}]
                        }
                    synth_response = await self._post_with_retries(
                        url, synth_payload, model=target_model
                    )
                    synth_data = self._response_data(synth_response)
                    _, parts = self._candidate(synth_data)
                    final_text = "".join(
                        part["text"]
                        for part in parts
                        if isinstance(part.get("text"), str)
                    )

                if not final_text:
                    raise SpritesGatewayError(
                        "Gemini function loop returned no synthesis text",
                        failure_kind="invalid_response",
                    )
                return {
                    "text": final_text.strip(),
                    "tool_calls_executed": tool_calls_executed,
                    "turns_count": min(max_turns, max(1, len(tool_calls_executed))),
                    "model_used": target_model,
                }
            except SpritesGatewayError as exc:
                last_error = exc
                if not self._retryable(exc):
                    raise
                logger.warning(
                    "gemini_loop_model_failed",
                    model=target_model,
                    status=exc.status_code,
                    failure_kind=exc.failure_kind,
                )

        raise SpritesGatewayError(
            "Gemini function calling failed for configured models",
            status_code=last_error.status_code if last_error else 0,
            failure_kind=last_error.failure_kind if last_error else "timeout",
        ) from None
