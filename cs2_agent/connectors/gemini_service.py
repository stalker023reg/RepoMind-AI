"""Google Gemini Service with Multi-Turn Function Calling via Sprites Gateway."""

from __future__ import annotations

import json
from typing import Any, Callable, Coroutine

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
        """Single-turn generateContent with model fallback."""
        if len(prompt) > settings.max_diff_chars:
            prompt = prompt[:settings.max_diff_chars] + "\n\n[TRUNCATED DUE TO SIZE LIMIT]"

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": 8192},
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if tools:
            payload["tools"] = tools

        models_to_try = [model or self.primary_model] + [
            m for m in self.fallback_models if m != (model or self.primary_model)
        ]

        last_error = None
        for target_model in models_to_try:
            url = f"{self.base_url}/v1beta/models/{target_model}:generateContent"
            try:
                resp = await self.client.post(url, json_data=payload)
                data = resp.json()
                candidates = data.get("candidates", [])
                if not candidates:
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
            except Exception as e:
                last_error = e
                logger.warning("gemini_generate_failed_trying_fallback", model=target_model, error=str(e))
                continue

        raise SpritesGatewayError(f"All Gemini models failed. Last error: {last_error}")

    async def execute_function_calling_loop(
        self,
        initial_prompt: str,
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any]]],
        system_instruction: str | None = None,
        model: str | None = None,
        max_turns: int = 5,
    ) -> dict[str, Any]:
        """
        True Autonomous Multi-Turn Gemini Function Calling Loop:
        1. Sends initial prompt with function declarations.
        2. Gemini chooses which tool to call (or multiple in sequence).
        3. Agent executes the chosen tool.
        4. Injects functionResponse with preserved thoughtSignature back into conversation.
        5. Gemini inspects the result and either calls another tool or concludes with analysis.
        """
        models_to_try = [model or self.primary_model] + [
            m for m in self.fallback_models if m != (model or self.primary_model)
        ]

        last_error = None
        for target_model in models_to_try:
            url = f"{self.base_url}/v1beta/models/{target_model}:generateContent"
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
                        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192},
                    }
                    if system_instruction:
                        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

                    logger.info("gemini_loop_turn_started", model=target_model, turn=turn)
                    resp = await self.client.post(url, json_data=payload)
                    data = resp.json()

                    candidates = data.get("candidates", [])
                    if not candidates:
                        break

                    parts = candidates[0].get("content", {}).get("parts", [])
                    fn_calls = [p for p in parts if "functionCall" in p]
                    text_parts = [p.get("text", "") for p in parts if "text" in p]

                    if text_parts:
                        final_text += "".join(text_parts)

                    if not fn_calls:
                        logger.info("gemini_loop_completed_autonomous_exit", model=target_model, turns=turn)
                        return {
                            "text": final_text.strip(),
                            "tool_calls_executed": tool_calls_executed,
                            "turns_count": turn,
                            "model_used": target_model,
                        }

                    # Model requested tool execution(s)
                    contents.append({"role": "model", "parts": parts})
                    response_parts: list[dict[str, Any]] = []

                    for fn_part in fn_calls:
                        fn_call = fn_part["functionCall"]
                        fn_name = fn_call["name"]
                        fn_args = fn_call.get("args", {})
                        logger.info("gemini_requested_tool", tool=fn_name, args=fn_args)

                        # Execute tool
                        tool_result = await tool_executor(fn_name, fn_args)
                        tool_calls_executed.append({
                            "turn": turn,
                            "tool": fn_name,
                            "args": fn_args,
                            "result_summary": str(tool_result)[:100],
                        })

                        response_parts.append({
                            "functionResponse": {
                                "name": fn_name,
                                "response": {"result": tool_result},
                            }
                        })

                    # Multi-turn history: Append tool responses with role: user as required by Gemini Developer API
                    contents.append({
                        "role": "user",
                        "parts": response_parts,
                    })

                # If reached max_turns without natural exit, synthesize final technical report
                if not final_text and tool_calls_executed:
                    logger.info("gemini_loop_synthesizing_final_report", turns=max_turns)
                    contents.append({
                        "role": "user",
                        "parts": [{
                            "text": (
                                "You have completed your tool inspections. "
                                "Now synthesize your final executive technical dossier covering:\n"
                                "1. 📌 CONFIRMED FACTS: Exact files and diff lines.\n"
                                "2. ⚙️ TECHNICAL INFERENCE: C++ schema and engine deductions.\n"
                                "3. 💡 HYPOTHESIZED IMPACT: Gameplay effects (clearly marked as HYPOTHESIS).\n"
                                "4. ⚠️ UNCONFIRMED SPECULATION: Note unverified community tooling risks.\n"
                                "Base all statements strictly on the evidence gathered."
                            )
                        }],
                    })
                    synth_payload: dict[str, Any] = {
                        "contents": contents,
                        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192},
                    }
                    if system_instruction:
                        synth_payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
                    synth_resp = await self.client.post(url, json_data=synth_payload)
                    synth_data = synth_resp.json()
                    candidates = synth_data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        final_text = "".join(p.get("text", "") for p in parts if "text" in p)

                return {
                    "text": final_text.strip(),
                    "tool_calls_executed": tool_calls_executed,
                    "turns_count": max_turns,
                    "model_used": target_model,
                }

            except Exception as e:
                last_error = e
                logger.warning("gemini_loop_failed_on_model", model=target_model, error=str(e))
                continue

        raise SpritesGatewayError(f"Function calling loop failed on all models: {last_error}")
