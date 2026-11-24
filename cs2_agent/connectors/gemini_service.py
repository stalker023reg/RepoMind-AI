"""Google Gemini Service utilizing official Sprites Gemini Connector."""

from __future__ import annotations

import json
from typing import Any

from cs2_agent.connectors.gateway_client import SpritesGatewayClient, SpritesGatewayError
from cs2_agent.core.config import settings
from cs2_agent.core.logging import get_logger

logger = get_logger("gemini_service")


class GeminiService:
    """Interacts with Google Gemini Developer API via Sprites Gateway (zero raw tokens)."""

    def __init__(self, client: SpritesGatewayClient | None = None) -> None:
        self.client = client or SpritesGatewayClient()
        self.base_url = settings.gateway_gemini_url.rstrip("/")
        self.primary_model = settings.primary_gemini_model
        self.fallback_models = settings.fallback_gemini_models

    async def list_models(self) -> list[dict[str, Any]]:
        """List available models to verify API health."""
        url = f"{self.base_url}/v1beta/models"
        resp = await self.client.get(url)
        return resp.json().get("models", [])

    async def generate_content(
        self,
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """
        Generate content using verified Google Gemini model.
        
        Enforces:
        - Payload size cap (<7 MB to respect 8 MB connector ceiling).
        - Model fallback from primary (gemini-3.5-flash-lite) to fallback models.
        - Structured JSON / function calling payload.
        """
        # Truncate prompt if exceeding safe character limit
        if len(prompt) > settings.max_diff_chars:
            logger.warning(
                "prompt_exceeds_cap_truncating",
                original_len=len(prompt),
                capped_len=settings.max_diff_chars,
            )
            prompt = prompt[:settings.max_diff_chars] + "\n\n[TRUNCATED DUE TO SIZE LIMIT]"

        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}],
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 8192,
            },
        }

        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        if tools:
            payload["tools"] = tools

        models_to_try = [model or self.primary_model] + [
            m for m in self.fallback_models if m != (model or self.primary_model)
        ]

        last_error = None
        for target_model in models_to_try:
            url = f"{self.base_url}/v1beta/models/{target_model}:generateContent"
            try:
                logger.info("gemini_request_started", model=target_model)
                resp = await self.client.post(url, json_data=payload)
                data = resp.json()

                candidates = data.get("candidates", [])
                if not candidates:
                    logger.warning("gemini_no_candidates", model=target_model, data=data)
                    continue

                text_content = ""
                function_calls: list[dict[str, Any]] = []

                for part in candidates[0].get("content", {}).get("parts", []):
                    if "text" in part:
                        text_content += part["text"]
                    if "functionCall" in part:
                        function_calls.append(part["functionCall"])

                return {
                    "text": text_content.strip(),
                    "function_calls": function_calls,
                    "model_used": target_model,
                    "raw_response": data,
                }

            except SpritesGatewayError as e:
                last_error = e
                logger.warning(
                    "gemini_model_failed_trying_fallback",
                    model=target_model,
                    status=e.status_code,
                    error=str(e),
                )
                if e.status_code == 404:
                    # Deprecated model, don't retry this model
                    continue
                if e.status_code in (503, 429):
                    # Rate limit or high demand, move to next model
                    continue
                raise

        raise SpritesGatewayError(f"All Gemini models failed. Last error: {last_error}")
