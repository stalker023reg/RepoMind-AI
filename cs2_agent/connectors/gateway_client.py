"""Backward-compatible re-export of SpritesGatewayClient from repomind.connectors.gateway."""

from repomind.connectors.gateway import SpritesGatewayClient, SpritesGatewayError

__all__ = ["SpritesGatewayClient", "SpritesGatewayError"]
