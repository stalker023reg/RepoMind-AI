"""Generic tokenless HTTP client for Fly.io Sprites Gateway."""

from __future__ import annotations

import asyncio
import ipaddress
import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from repomind.core.config import settings
from repomind.core.logging import get_logger

logger = get_logger("gateway")

ALLOWED_TARBALL_REDIRECT_HOSTS: frozenset[str] = frozenset({
    "codeload.github.com",
    "objects.githubusercontent.com",
})
REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
MAX_TARBALL_REDIRECTS: int = 5
SPRITES_GATEWAY_HOST = "api.sprites.dev"


def get_trusted_gateway_hosts() -> frozenset[str]:
    """Return trusted HTTPS gateway hostnames configured in settings (default: api.sprites.dev)."""
    hosts: set[str] = set()
    hosts.add(SPRITES_GATEWAY_HOST)
    for configured_url in (settings.gateway_github_url,):
        parsed = urlparse(configured_url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if parsed.scheme.lower() == "https" and host:
            hosts.add(host)
    return frozenset(hosts)


def _validate_strict_https_url(
    url_str: str,
    *,
    allowed_hosts: frozenset[str],
    context_label: str,
) -> tuple[str, str]:
    """
    Validate an HTTPS URL strictly:
    - HTTPS scheme only
    - standard port 443 only (omitted port or explicit :443)
    - no embedded credentials
    - no localhost / .localhost / .local / .internal / IP literals
    - host MUST be an exact member of allowed_hosts
    Returns (canonical_url, normalized_host).
    """
    parsed = urlparse(url_str)
    if parsed.scheme.lower() != "https":
        raise SpritesGatewayError(
            f"Forbidden non-HTTPS {context_label} scheme: {parsed.scheme!r}",
            status_code=403,
        )
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise SpritesGatewayError(
            f"Forbidden userinfo/credentials in {context_label} URL",
            status_code=403,
        )
    raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not raw_host:
        raise SpritesGatewayError(f"{context_label} URL missing hostname", status_code=403)

    netloc_hostport = parsed.netloc.rsplit("@", 1)[-1]
    if netloc_hostport.endswith(":"):
        raise SpritesGatewayError(f"Malformed trailing colon port in {context_label} URL", status_code=403)
    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise SpritesGatewayError(f"Invalid port in {context_label} URL: {exc}", status_code=403) from exc
    if explicit_port is not None and explicit_port != 443:
        raise SpritesGatewayError(
            f"Forbidden non-443 HTTPS port {explicit_port} in {context_label} URL",
            status_code=403,
        )

    if raw_host == "localhost" or raw_host.endswith((".localhost", ".local", ".internal")):
        raise SpritesGatewayError(
            f"Forbidden local/internal {context_label} host: {raw_host!r}",
            status_code=403,
        )
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        pass
    else:
        raise SpritesGatewayError(
            f"Forbidden direct IP {context_label} target: {raw_host!r}",
            status_code=403,
        )
    if raw_host not in allowed_hosts:
        raise SpritesGatewayError(
            f"{context_label} host {raw_host!r} is not in allowlist {sorted(allowed_hosts)}",
            status_code=403,
        )
    return url_str, raw_host


def validate_redirect_target_url(
    target_url: str,
    *,
    base_url: str,
    allowed_hosts: frozenset[str] | None = None,
) -> str:
    """
    Validate and canonicalize an HTTP redirect Location against SSRF, non-443 ports, and arbitrary egress.

    Callers may only restrict within the trusted host pool (trusted gateway hosts + approved GitHub
    tarball download hosts); supplying any external untrusted host is strictly rejected.
    """
    trusted_pool = get_trusted_gateway_hosts() | ALLOWED_TARBALL_REDIRECT_HOSTS
    if allowed_hosts is None:
        effective_hosts = trusted_pool
    else:
        normalized_requested = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts)
        if not normalized_requested.issubset(trusted_pool):
            untrusted = sorted(normalized_requested - trusted_pool)
            raise SpritesGatewayError(
                f"Untrusted hosts forbidden in redirect allowlist: {untrusted}",
                status_code=403,
            )
        effective_hosts = normalized_requested

    resolved = urljoin(base_url, target_url)
    validated_url, _ = _validate_strict_https_url(
        resolved,
        allowed_hosts=effective_hosts,
        context_label="redirect target",
    )
    return validated_url


class SpritesGatewayError(Exception):
    """Raised when Sprites Gateway request fails."""

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        response_text: str = "",
        *,
        failure_kind: str = "http",
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text
        self.failure_kind = failure_kind
        self.retry_after_seconds = retry_after_seconds


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse numeric or HTTP-date Retry-After metadata without exposing the header."""
    if not value:
        return None
    try:
        seconds = float(value)
        if math.isfinite(seconds):
            return max(0.0, seconds)
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


class SpritesGatewayClient:
    """
    HTTP client routing tokenless requests through Fly.io Sprites Gateway.

    Inside a Fly.io Sprite, requests are routed to api.sprites.dev with ZERO
    raw credentials. The gateway injects encrypted organization credentials on the fly.
    """

    def __init__(
        self,
        timeout_seconds: float | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout = timeout_seconds or settings.http_timeout_seconds
        self.transport = transport

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        """Execute GET request with automatic retry on transient status codes."""
        return await self._request("GET", url, params=params, headers=headers, max_retries=max_retries)

    async def post(
        self,
        url: str,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        """Execute POST request with automatic retry on transient status codes."""
        return await self._request("POST", url, json_data=json_data, headers=headers, max_retries=max_retries)

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
    ) -> httpx.Response:
        req_headers = {"User-Agent": "RepoMind-AI/0.2.0"}
        if headers:
            req_headers.update(headers)

        # Enforce ZERO raw Authorization headers in Sprite requests
        req_headers.pop("Authorization", None)

        delay = 1.0
        for attempt in range(1, max_retries + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout, transport=self.transport
                ) as client:
                    resp = await client.request(
                        method=method,
                        url=url,
                        params=params,
                        json=json_data,
                        headers=req_headers,
                    )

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

                    logger.error(
                        "gateway_request_error",
                        method=method,
                        status=resp.status_code,
                    )
                    raise SpritesGatewayError(
                        f"Gateway returned HTTP {resp.status_code}",
                        status_code=resp.status_code,
                        failure_kind="rate_limit" if resp.status_code == 429 else "http",
                        retry_after_seconds=_retry_after_seconds(
                            resp.headers.get("Retry-After")
                        ),
                    )

            except httpx.TimeoutException:
                logger.warning("gateway_timeout", attempt=attempt)
                if attempt == max_retries:
                    raise SpritesGatewayError(
                        "Gateway request timed out", failure_kind="timeout"
                    ) from None
                await asyncio.sleep(delay)
                delay *= 2
            except httpx.RequestError:
                logger.error("gateway_network_error", attempt=attempt)
                if attempt == max_retries:
                    raise SpritesGatewayError(
                        "Gateway network request failed", failure_kind="network"
                    ) from None
                await asyncio.sleep(delay)
                delay *= 2

        raise SpritesGatewayError("Max retries exceeded without successful response")

    async def get_bytes(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_bytes: int = 10 * 1024 * 1024,
        max_retries: int = 4,
        follow_redirects: bool = True,
        allowed_redirect_hosts: frozenset[str] | None = None,
        max_redirects: int = MAX_TARBALL_REDIRECTS,
    ) -> tuple[bytes, dict[str, str]]:
        """
        Stream-download binary response with manual per-hop redirect allowlist validation
        and strict in-flight max_bytes enforcement. Never sends Authorization headers.
        """
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")

        trusted_gateways = get_trusted_gateway_hosts()
        _validate_strict_https_url(
            url,
            allowed_hosts=trusted_gateways,
            context_label="initial gateway",
        )

        trusted_pool = trusted_gateways | ALLOWED_TARBALL_REDIRECT_HOSTS
        if allowed_redirect_hosts is None:
            allowed_frozen = trusted_pool
        else:
            normalized_override = frozenset(
                h.strip().lower().rstrip(".") for h in allowed_redirect_hosts
            )
            if not normalized_override.issubset(trusted_pool):
                untrusted = sorted(normalized_override - trusted_pool)
                raise SpritesGatewayError(
                    f"Cannot expand redirect allowlist with untrusted host(s): {untrusted}",
                    status_code=403,
                )
            allowed_frozen = normalized_override

        base_headers = {"User-Agent": "RepoMind-AI/0.2.0"}
        if headers:
            for k, v in headers.items():
                if str(k).lower() != "authorization":
                    base_headers[str(k)] = v

        delay = 1.0
        for attempt in range(1, max_retries + 1):
            current_url = url
            current_params = params
            redirects_followed = 0
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout,
                    follow_redirects=False,
                ) as client:
                    while True:
                        hop_headers = dict(base_headers)
                        hop_headers.pop("Authorization", None)
                        hop_headers.pop("authorization", None)
                        async with client.stream(
                            "GET",
                            current_url,
                            params=current_params,
                            headers=hop_headers,
                        ) as resp:
                            if resp.status_code in REDIRECT_STATUS_CODES:
                                if not follow_redirects:
                                    raise SpritesGatewayError(
                                        f"Redirect rejected (HTTP {resp.status_code})",
                                        status_code=resp.status_code,
                                    )
                                location = resp.headers.get("Location") or resp.headers.get("location")
                                if not location:
                                    raise SpritesGatewayError(
                                        f"Redirect HTTP {resp.status_code} missing Location header",
                                        status_code=resp.status_code,
                                    )
                                redirects_followed += 1
                                if redirects_followed > max_redirects:
                                    raise SpritesGatewayError(
                                        f"Redirect count exceeded limit ({max_redirects})",
                                        status_code=310,
                                    )
                                current_url = validate_redirect_target_url(
                                    location,
                                    base_url=current_url,
                                    allowed_hosts=allowed_frozen,
                                )
                                # Subsequent redirect hops use the target URL directly cleanly.
                                current_params = None
                                continue

                            if resp.status_code in (500, 502, 503, 504, 429) and attempt < max_retries:
                                wait_secs = max(delay, 4.0) if resp.status_code == 429 else delay
                                logger.warning(
                                    "gateway_stream_retryable_error",
                                    status=resp.status_code,
                                    attempt=attempt,
                                    next_delay=wait_secs,
                                )
                                await asyncio.sleep(wait_secs)
                                delay = min(wait_secs * 2, 12.0)
                                break

                            if resp.status_code not in (200, 201):
                                raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                                error_msg = f"Gateway returned HTTP {resp.status_code}: {raw_err[:200]}"
                                raise SpritesGatewayError(
                                    error_msg,
                                    status_code=resp.status_code,
                                    response_text=raw_err,
                                )

                            content_len_hdr = resp.headers.get("Content-Length")
                            if content_len_hdr is not None:
                                try:
                                    advertised = int(content_len_hdr)
                                except ValueError:
                                    advertised = -1
                                if advertised > max_bytes:
                                    raise SpritesGatewayError(
                                        f"Gateway payload Content-Length {advertised} exceeds max_bytes {max_bytes}",
                                        status_code=413,
                                    )

                            buf = bytearray()
                            async for chunk in resp.aiter_bytes():
                                buf.extend(chunk)
                                if len(buf) > max_bytes:
                                    raise SpritesGatewayError(
                                        f"Gateway stream exceeded max_bytes limit ({max_bytes})",
                                        status_code=413,
                                    )
                            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                            return bytes(buf), resp_headers

            except SpritesGatewayError:
                raise
            except httpx.TimeoutException as e:
                logger.warning("gateway_stream_timeout", attempt=attempt, error=str(e))
                if attempt == max_retries:
                    raise SpritesGatewayError(f"Gateway request timed out: {e}") from e
                await asyncio.sleep(delay)
                delay *= 2
            except httpx.RequestError as e:
                logger.error("gateway_stream_network_error", error=str(e))
                if attempt == max_retries:
                    raise SpritesGatewayError(
                        f"Network error communicating with gateway: {e}"
                    ) from e
                await asyncio.sleep(delay)
                delay *= 2

        raise SpritesGatewayError("Max retries exceeded without successful stream response")
