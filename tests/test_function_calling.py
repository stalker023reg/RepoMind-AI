"""Unit tests for true multi-turn Gemini Function Calling loop."""

import pytest
from unittest.mock import AsyncMock, MagicMock
from cs2_agent.connectors.gemini_service import GeminiService
from cs2_agent.connectors.gateway_client import SpritesGatewayClient


@pytest.mark.asyncio
async def test_multi_turn_function_calling_autonomy():
    """
    Simulates genuine multi-turn autonomous tool calling:
    Turn 1: Gemini calls get_commit_overview
    Turn 2: Gemini receives tool response and calls inspect_schema_changes
    Turn 3: Gemini receives schema result and returns final technical conclusion (no function calls)
    """
    mock_client = MagicMock(spec=SpritesGatewayClient)

    # Response 1: Model requests get_commit_overview
    resp_turn_1 = MagicMock()
    resp_turn_1.json.return_value = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "thoughtSignature": "simulated_thought_sig_turn1",
                            "functionCall": {
                                "name": "get_commit_overview",
                                "args": {},
                            },
                        }
                    ],
                }
            }
        ]
    }

    # Response 2: Model requests inspect_schema_changes
    resp_turn_2 = MagicMock()
    resp_turn_2.json.return_value = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "thoughtSignature": "simulated_thought_sig_turn2",
                            "functionCall": {
                                "name": "inspect_schema_changes",
                                "args": {},
                            },
                        }
                    ],
                }
            }
        ]
    }

    # Response 3: Model finishes and produces technical analysis text
    resp_turn_3 = MagicMock()
    resp_turn_3.json.return_value = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "text": "Executive Analysis: Update modifies player pawn schema fields with network implications."
                        }
                    ],
                }
            }
        ]
    }

    mock_client.post = AsyncMock(side_effect=[resp_turn_1, resp_turn_2, resp_turn_3])

    gemini = GeminiService(client=mock_client)

    tool_execution_log = []

    async def mock_tool_executor(name: str, args: dict):
        tool_execution_log.append((name, args))
        if name == "get_commit_overview":
            return {"patch_version": "1.40.5.0", "files_count": 35}
        elif name == "inspect_schema_changes":
            return {"modified_classes": ["C_CSPlayerPawn"]}
        return {"error": "unknown"}

    dummy_tools = [
        {
            "function_declarations": [
                {"name": "get_commit_overview", "description": "Overview"},
                {"name": "inspect_schema_changes", "description": "Schemas"},
            ]
        }
    ]

    result = await gemini.execute_function_calling_loop(
        initial_prompt="Investigate commit 123",
        tools=dummy_tools,
        tool_executor=mock_tool_executor,
        max_turns=5,
    )

    # Verify autonomous progression
    assert len(tool_execution_log) == 2
    assert tool_execution_log[0][0] == "get_commit_overview"
    assert tool_execution_log[1][0] == "inspect_schema_changes"
    assert result["turns_count"] == 3
    assert "Executive Analysis" in result["text"]

    # Verify that mock_client.post was called 3 times
    assert mock_client.post.call_count == 3

    # Verify conversation history payload structure on final turn
    call_args_turn_3 = mock_client.post.call_args_list[2]
    payload_turn_3 = call_args_turn_3.kwargs["json_data"]
    contents = payload_turn_3["contents"]

    # contents: [user initial, model turn 1, user functionResponse 1, model turn 2, user functionResponse 2]
    assert len(contents) == 5
    assert contents[0]["role"] == "user"
    assert contents[1]["role"] == "model"
    assert "thoughtSignature" in contents[1]["parts"][0]
    assert contents[1]["parts"][0]["functionCall"]["name"] == "get_commit_overview"
    assert contents[2]["role"] == "user"
    assert "functionResponse" in contents[2]["parts"][0]
    assert contents[2]["parts"][0]["functionResponse"]["name"] == "get_commit_overview"
    assert contents[3]["role"] == "model"
    assert contents[3]["parts"][0]["functionCall"]["name"] == "inspect_schema_changes"
    assert contents[4]["role"] == "user"
    assert contents[4]["parts"][0]["functionResponse"]["name"] == "inspect_schema_changes"


@pytest.mark.asyncio
async def test_gemini_model_fallback():
    """Verify that when primary model fails, fallback model is tried."""
    mock_client = MagicMock(spec=SpritesGatewayClient)

    # First call fails with 503
    mock_client.post = AsyncMock(
        side_effect=[
            Exception("503 Service Unavailable"),
            MagicMock(json=lambda: {
                "candidates": [{"content": {"parts": [{"text": "Fallback model response"}]}}]
            }),
        ]
    )

    gemini = GeminiService(client=mock_client)
    res = await gemini.generate_content("Hello")

    assert res["text"] == "Fallback model response"
    assert mock_client.post.call_count == 2
