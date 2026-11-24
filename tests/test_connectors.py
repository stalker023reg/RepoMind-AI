"""Unit tests for SpritesGatewayClient and GitHubService."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
from cs2_agent.connectors.gateway_client import SpritesGatewayClient, SpritesGatewayError
from cs2_agent.connectors.github_service import GitHubService


@pytest.mark.asyncio
async def test_gateway_client_retry_on_503():
    client = SpritesGatewayClient(timeout_seconds=5.0)

    mock_resp_503 = MagicMock()
    mock_resp_503.status_code = 503
    mock_resp_503.text = "Service Unavailable"

    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.json.return_value = {"status": "ok"}

    mock_httpx_instance = MagicMock()
    mock_httpx_instance.request = AsyncMock(side_effect=[mock_resp_503, mock_resp_200])

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value = mock_httpx_instance
        resp = await client.get("https://api.sprites.dev/test", max_retries=2)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert mock_httpx_instance.request.call_count == 2


@pytest.mark.asyncio
async def test_gateway_client_exhausts_retries():
    client = SpritesGatewayClient(timeout_seconds=5.0)

    mock_resp_503 = MagicMock()
    mock_resp_503.status_code = 503
    mock_resp_503.text = "Service Unavailable"

    mock_httpx_instance = MagicMock()
    mock_httpx_instance.request = AsyncMock(return_value=mock_resp_503)

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value = mock_httpx_instance
        with pytest.raises(SpritesGatewayError) as exc_info:
            await client.get("https://api.sprites.dev/test", max_retries=1)
        assert exc_info.value.status_code == 503


def test_github_service_steam_inf_parsing():
    raw_steam_inf = (
        "ClientVersion=2000950\n"
        "ServerVersion=2000950\n"
        "PatchVersion=1.40.5.0\n"
        "ProductName=csgo\n"
        "appID=730\n"
    )

    info = GitHubService.parse_steam_inf(raw_steam_inf)
    assert info is not None
    assert info.client_version == "2000950"
    assert info.server_version == "2000950"
    assert info.patch_version == "1.40.5.0"
    assert info.product_name == "csgo"
