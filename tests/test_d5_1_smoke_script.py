"""Unit tests for scripts/run_d5_1_smoke.py (mocked Sprites API, zero real API calls)."""

from __future__ import annotations

import getpass
import sys
import warnings

import pytest

from repomind.sandbox.client import MockSpritesClient, SpritesClientError
from scripts import run_d5_1_smoke


def test_no_tty_aborts_before_getpass_or_api(monkeypatch) -> None:
    class _NonTTY:
        def isatty(self) -> bool:
            return False

    getpass_called = False

    def _fail_getpass(_prompt: str = "") -> str:
        nonlocal getpass_called
        getpass_called = True
        return "should-not-be-called"

    monkeypatch.setattr(sys, "stdin", _NonTTY())
    monkeypatch.setattr(sys, "argv", ["run_d5_1_smoke.py"])
    monkeypatch.setattr(getpass, "getpass", _fail_getpass)

    rc = run_d5_1_smoke.main()
    assert rc == 2
    assert getpass_called is False


def test_getpass_warning_aborts_without_visible_fallback(monkeypatch) -> None:
    class _TTY:
        def isatty(self) -> bool:
            return True

    def _warn_getpass(_prompt: str = "") -> str:
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        return "visible-fallback-token"

    monkeypatch.setattr(sys, "stdin", _TTY())
    monkeypatch.setattr(sys, "argv", ["run_d5_1_smoke.py"])
    monkeypatch.setattr(getpass, "getpass", _warn_getpass)

    rc = run_d5_1_smoke.main()
    assert rc == 2


@pytest.mark.asyncio
async def test_sdk_exception_with_token_like_strings_is_redacted(capsys) -> None:
    fake_token = "stalker/org123/tok456/super_secret_token_value_999"
    client = MockSpritesClient()
    client.fail_on_set_policy = SpritesClientError(
        f"401 Unauthorized for Bearer {fake_token} and token={fake_token} and secret=abcdefghijklmnopqrstuvwxyz1234"
    )

    rc = await run_d5_1_smoke.run_smoke(fake_token, adapter=client, sprite_name="repomind-worker-smoke-redact01")
    assert rc == 1
    captured = capsys.readouterr()
    assert fake_token not in captured.out
    assert fake_token not in captured.err
    assert "abcdefghijklmnopqrstuvwxyz1234" not in captured.err
    assert "[REDACTED]" in captured.err


@pytest.mark.asyncio
async def test_network_policy_apply_failure_cleans_up_and_confirms(capsys) -> None:
    client = MockSpritesClient()
    client.fail_on_set_policy = SpritesClientError("network policy endpoint error")

    rc = await run_d5_1_smoke.run_smoke("dummy-token", adapter=client, sprite_name="repomind-worker-smoke-polfail1")
    assert rc == 1
    assert "repomind-worker-smoke-polfail1" not in client.sprites
    assert client.call_log.count("create_sprite:repomind-worker-smoke-polfail1") == 1
    assert "destroy_sprite:repomind-worker-smoke-polfail1" in client.call_log
    captured = capsys.readouterr()
    assert "CONFIRMED:" in captured.err


@pytest.mark.asyncio
async def test_network_policy_verify_mismatch_cleans_up_and_confirms(capsys) -> None:
    client = MockSpritesClient()
    client.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]

    rc = await run_d5_1_smoke.run_smoke("dummy-token", adapter=client, sprite_name="repomind-worker-smoke-polmis01")
    assert rc == 1
    assert "repomind-worker-smoke-polmis01" not in client.sprites
    assert "destroy_sprite:repomind-worker-smoke-polmis01" in client.call_log
    captured = capsys.readouterr()
    assert "CONFIRMED:" in captured.err


@pytest.mark.asyncio
async def test_destroy_failure_reports_cleanup_not_confirmed(capsys) -> None:
    client = MockSpritesClient()
    client.fail_on_destroy = SpritesClientError("delete failed")

    rc = await run_d5_1_smoke.run_smoke("dummy-token", adapter=client, sprite_name="repomind-worker-smoke-delfail1")
    assert rc == 1
    assert "repomind-worker-smoke-delfail1" in client.sprites
    captured = capsys.readouterr()
    assert "CLEANUP NOT CONFIRMED" in captured.err


@pytest.mark.asyncio
async def test_ambiguous_create_failure_never_creates_second_sprite_and_cleans_up(capsys) -> None:
    client = MockSpritesClient()
    # Simulate server creating the sprite before client receives a TimeoutError
    client.seed_sprite("repomind-worker-smoke-ambig001", "2026-11-26T22:50:00Z")
    client.seed_sprite("cs2-intelligence-agent", "2026-11-26T00:00:00Z")
    client.fail_on_create = TimeoutError("HTTP read timeout after server create")

    rc = await run_d5_1_smoke.run_smoke("dummy-token", adapter=client, sprite_name="repomind-worker-smoke-ambig001")
    assert rc == 1
    # Only 1 create attempt, never a second sprite
    create_calls = [c for c in client.call_log if c.startswith("create_sprite:")]
    assert len(create_calls) == 1
    assert "repomind-worker-smoke-ambig001" not in client.sprites
    assert "cs2-intelligence-agent" in client.sprites
    captured = capsys.readouterr()
    assert "CONFIRMED:" in captured.err
