"""Safe interactive D5.1 Smoke Test for real Fly.io Sprites SDK (sprites-py==0.7.2).

Strictly executes ONE cycle:
  create -> apply deny-all -> verify deny-all -> destroy -> verify destruction.

Zero files uploaded, zero commands run inside Worker, zero token persistence.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import re
import sys
import uuid
import warnings
from pathlib import Path

# Ensure repo root is on sys.path when invoked directly as `python scripts/run_d5_1_smoke.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from repomind.sandbox.client import SpritesClientProtocol, SpritesPyAdapter  # noqa: E402
from repomind.sandbox.models import DENY_ALL_EGRESS_RULES, WORKER_NAME_PATTERN  # noqa: E402

_AUTH_HEADER_RE = re.compile(r"(?i)(Bearer|FlyV1)\s+[A-Za-z0-9._~+/=-]+")
_SLASH_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9._~+/=-]+")
_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9_~+/=-]{24,}")


def sanitize_exception_message(exc: BaseException, token: str | None = None) -> str:
    """Return a safe exception summary with any token-like substrings redacted."""
    msg = str(exc) or ""
    if token:
        msg = msg.replace(token, "[REDACTED]")
    msg = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", msg)
    msg = _SLASH_TOKEN_RE.sub("[REDACTED_TOKEN]", msg)
    msg = _LONG_SECRET_RE.sub("[REDACTED_SECRET]", msg)
    if len(msg) > 240:
        msg = msg[:237] + "..."
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def read_token_interactively() -> str:
    """Require an interactive TTY with hidden input; forbid visible fallback."""
    if sys.stdin is None or not sys.stdin.isatty():
        raise RuntimeError("Interactive TTY is required for hidden token input; aborting.")

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            token = getpass.getpass("Enter SPRITES_API_TOKEN (input hidden): ").strip()
        except getpass.GetPassWarning as exc:
            raise RuntimeError("Hidden terminal input is unavailable; visible fallback is forbidden.") from exc
        except (EOFError, KeyboardInterrupt) as exc:
            raise RuntimeError("Token input cancelled.") from exc

    if not token:
        raise RuntimeError("SPRITES_API_TOKEN is empty; aborting before any API call.")
    return token


async def run_smoke(
    token: str,
    adapter: SpritesClientProtocol | None = None,
    sprite_name: str | None = None,
) -> int:
    """Execute exactly one smoke-test cycle with strict fail-closed cleanup verification."""
    unique_id = uuid.uuid4().hex[:8]
    target_name = sprite_name or f"repomind-worker-smoke-{unique_id}"
    if not WORKER_NAME_PATTERN.match(target_name) or not target_name.startswith("repomind-worker-smoke-"):
        print(f"[ERROR] Invalid smoke sprite name generated: {target_name}", file=sys.stderr)
        return 2

    client: SpritesClientProtocol = adapter if adapter is not None else SpritesPyAdapter(token=token)
    create_attempted = False
    destroyed_and_verified = False

    print(f"[D5.1] Target Worker Sprite: {target_name}")
    print("[D5.1] Policy: deny-all ({'domain': '*', 'action': 'deny'})")

    try:
        # 1. Create exactly one Worker Sprite (never retry / never create a second Sprite)
        create_attempted = True
        print("[1/5] Creating Sprite via SpritesPyAdapter.create_sprite...")
        await client.create_sprite(target_name)
        print(f"[1/5] OK: Created {target_name}")

        # 2. Apply deny-all network policy
        expected_rules = [dict(r) for r in DENY_ALL_EGRESS_RULES]
        print("[2/5] Applying deny-all Network Policy via SpritesPyAdapter.set_network_policy...")
        await client.set_network_policy(target_name, expected_rules)
        print("[2/5] OK: Policy applied")

        # 3. Independently verify deny-all policy
        print("[3/5] Verifying Network Policy via SpritesPyAdapter.get_network_policy...")
        actual_rules = await client.get_network_policy(target_name)
        if actual_rules != expected_rules:
            print(
                f"[3/5] FAIL: Policy mismatch! expected={expected_rules}, actual={actual_rules}",
                file=sys.stderr,
            )
            return 1
        print(f"[3/5] OK: Verified policy == {actual_rules}")

        # 4. Destroy Worker Sprite
        print("[4/5] Destroying Sprite via SpritesPyAdapter.destroy_sprite...")
        await client.destroy_sprite(target_name)
        print(f"[4/5] OK: destroy_sprite returned for {target_name}")

        # 5. Independently verify Sprite no longer exists
        print("[5/5] Verifying absence via SpritesPyAdapter.list_sprites...")
        remaining = await client.list_sprites(prefix=target_name)
        still_exists = any(item.get("name") == target_name for item in remaining)
        if still_exists:
            print(f"[5/5] FAIL: CLEANUP NOT CONFIRMED — {target_name} still exists!", file=sys.stderr)
            return 1

        destroyed_and_verified = True
        print(f"[5/5] OK: Confirmed {target_name} no longer exists")
        print("[D5.1] SMOKE TEST PASSED (zero files transferred, zero worker commands executed)")
        return 0

    except Exception as exc:
        print(f"[D5.1] ERROR during smoke test: {sanitize_exception_message(exc, token)}", file=sys.stderr)
        return 1

    finally:
        if create_attempted and not destroyed_and_verified:
            cleanup_confirmed = False
            try:
                matches = await client.list_sprites(prefix=target_name)
                exact = [
                    m for m in matches
                    if m.get("name") == target_name and str(m.get("name", "")).startswith("repomind-worker-smoke-")
                ]
                if exact:
                    print(f"[CLEANUP] Found {target_name}; executing destroy_sprite...", file=sys.stderr)
                    await client.destroy_sprite(target_name)
                else:
                    # Attempt direct destroy even if list_sprites missed a transitioning Sprite
                    await client.destroy_sprite(target_name)

                # Independent verification after cleanup destroy
                post_check = await client.list_sprites(prefix=target_name)
                still_present = any(item.get("name") == target_name for item in post_check)
                if not still_present:
                    cleanup_confirmed = True
                    print(f"[CLEANUP] CONFIRMED: {target_name} destroyed and absent.", file=sys.stderr)
            except Exception as cleanup_exc:
                print(
                    f"[CLEANUP] Error during cleanup: {sanitize_exception_message(cleanup_exc, token)}",
                    file=sys.stderr,
                )

            if not cleanup_confirmed:
                print(
                    f"[CLEANUP] CLEANUP NOT CONFIRMED for {target_name} — manual check required.",
                    file=sys.stderr,
                )


def main() -> int:
    if len(sys.argv) > 1:
        print("[ERROR] Passing token or arguments via CLI is forbidden.", file=sys.stderr)
        return 2

    try:
        token = read_token_interactively()
    except RuntimeError as exc:
        print(f"[ERROR] {sanitize_exception_message(exc)}", file=sys.stderr)
        return 2

    os.environ["SPRITES_API_TOKEN"] = token
    try:
        return asyncio.run(run_smoke(token))
    finally:
        os.environ.pop("SPRITES_API_TOKEN", None)
        token = ""


if __name__ == "__main__":
    raise SystemExit(main())
