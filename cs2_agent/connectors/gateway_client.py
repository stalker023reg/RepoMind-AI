"""Generic client for Fly.io Sprites Gateway."""

from __future__ import annotations

import asyncio
from typing import Any
import httpx

from cs2_agent.core.config import settings
from cs2_agent.core.logging import get_logger

logger = get_logger("gateway")


class SpritesGatewayError(Exception):
    """Raised when Sprites Gateway request fails."""

    def __init__(self, message: str, status_code: int = 0, response_text: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text


class SpritesGatewayClient:
    """
    HTTP client routing tokenless requests through Fly.io Sprites Gateway.
    
    Inside a Fly.io Sprite, requests are routed to api.sprites.dev with ZERO
    raw credentials. The gateway injects the organization's encrypted credentials.
    """

    def __init__(self, timeout_seconds: float | None = None) -> None:
        self.timeout = timeout_seconds or settings.http_timeout_seconds

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        """Execute GET request with automatic retry on 500/502/503/504/429."""
        return await self._request("GET", url, params=params, headers=headers, max_retries=max_retries)

    async def post(
        self,
        url: str,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        """Execute POST request with automatic retry on 500/502/503/504/429."""
        return await self._request("POST", url, json_data=json_data, headers=headers, max_retries=max_retries)

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 3,
    ) -> httpx.Response:
        req_headers = {"User-Agent": "CS2-Intelligence-Agent/0.1.0"}
        if headers:
            req_headers.update(headers)

        # Enforce ZERO raw Authorization headers in Sprite requests
        req_headers.pop("Authorization", None)

        delay = 1.0
        last_resp = None

        for attempt in range(1, max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.request(
                        method=method,
                        url=url,
                        params=params,
                        json=json_data,
                        headers=req_headers,
                    )
                    last_resp = resp

                    if resp.status_code in (200, 201):
                        return resp

                    if resp.status_code in (500, 502, 503, 504, 429) and attempt < max_retries:
                        wait_secs = max(delay, 4.0) if resp.status_code == 429 else delay
                        logger.warning(
                            "gateway_retryable_error",
                            method=method,
                            status=resp.status_code,
                            attempt=attempt,
                            next_delay=wait_secs,
                        )
                        await asyncio.sleep(wait_secs)
                        delay = min(wait_secs * 2, 12.0)
                        continue

                    # Non-retryable error
                    error_msg = f"Gateway returned HTTP {resp.status_code}: {resp.text[:200]}"
                    logger.error("gateway_request_error", method=method, status=resp.status_code, error=error_msg)
                    raise SpritesGatewayError(error_msg, status_code=resp.status_code, response_text=resp.text)

            except httpx.TimeoutException as e:
                logger.warning("gateway_timeout", attempt=attempt, error=str(e))
                if attempt == max_retries:
                    raise SpritesGatewayError(f"Gateway request timed out: {e}")
                await asyncio.sleep(delay)
                delay *= 2
            except httpx.RequestError as e:
                logger.error("gateway_network_error", error=str(e))
                if attempt == max_retries:
                    raise SpritesGatewayError(f"Network error communicating with gateway: {e}")
                await asyncio.sleep(delay)
                delay *= 2

        raise SpritesGatewayError("Max retries exceeded without successful response")
