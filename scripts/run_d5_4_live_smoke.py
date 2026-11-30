"""Interactive D5.4 Live Path A Smoke Test Runner (sprites-py==0.7.2).

Executes ONE real Path A infrastructure smoke test:
  1. Download & SHA-256 verify 19 wheels locally (BEFORE token prompt; zero subprocess token inheritance)
  2. Interactive hidden token prompt (never stored in os.environ or disk) + operator precondition confirmation
  3. Preflight: 0 existing repomind-worker-* Sprites
  4. Single create_sprite -> apply & verify deny-all -> upload wheels -> strict remote SHA-256 verify
     -> offline venv & pip install -> verify tool versions -> classified egress probe
     -> single-deadline bounded destroy & absence verification -> sanitized report.

Zero repository source code uploaded, zero Checkpoints created, zero token persistence.
"""

from __future__ import annotations

import asyncio
import getpass
import ipaddress
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import warnings
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from repomind.sandbox.client import SpritesClientProtocol, SpritesPyAdapter  # noqa: E402
from repomind.sandbox.diagnostics import (  # noqa: E402
    build_dns_rcode_probe_script,
    build_guest_policy_probe_script,
    classify_dns_rcode_probe,
    classify_guest_policy_probe,
)
from repomind.sandbox.models import (  # noqa: E402
    DENY_ALL_EGRESS_RULES,
    WORKER_NAME_PATTERN,
    WORKER_NAME_PREFIX,
    WORKER_TOOLS_VENV,
    WORKER_WHEELS_DIR,
    SandboxLimits,
)
from repomind.sandbox.wheels import WheelBundle, WheelBundleManager, parse_lockfile  # noqa: E402

_AUTH_HEADER_RE = re.compile(r"(?i)(Bearer|FlyV1)\s+[A-Za-z0-9._~+/=-]+")
_SLASH_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9._~+/=-]+")
_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9_~+/=-]{24,}")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
_PROBE_MARKER_RE = re.compile(r"^EGRESS_PROBE:([A-Z0-9_]+)(?:\s+(.*))?$")
_TCP_PROBE_MARKER_RE = re.compile(r"^DIRECT_TCP_PROBE:([A-Z0-9_]+)(?:\s+(.*))?$")
_TCP_META_LINE_RE = re.compile(r"^DIRECT_TCP_META:SUMMARY(?:\s+(.*))?$")
_CONNECT_BLOCKED_ERRNO_RE = re.compile(r"^(\d+)(?:\s+.*)?$")

_KNOWN_REPORT_STAGE_KEYS: frozenset[str] = frozenset({
    "preflight_list",
    "create_sprite",
    "apply_and_verify_policy",
    "upload_wheels",
    "verify_remote_hashes",
    "offline_install",
    "verify_tools",
    "guest_policy_check",
    "dns_rcode_probe",
    "internet_isolation_probe",
    "direct_tcp_isolation_probe",
    "cleanup_and_verify",
})

_KNOWN_REPORT_DIAGNOSTIC_LABELS: frozenset[str] = frozenset({
    "GUEST_POLICY_MATCH",
    "GUEST_POLICY_MISMATCH",
    "GUEST_POLICY_UNAVAILABLE",
    "GUEST_POLICY_MALFORMED",
})

_KNOWN_REPORT_PRESERVED_IDENTIFIERS: frozenset[str] = (
    _KNOWN_REPORT_STAGE_KEYS | _KNOWN_REPORT_DIAGNOSTIC_LABELS
)

_MAX_TCP_DETAIL_LINE_CHARS = 160
_MAX_TCP_DETAIL_LINES = 12
_MAX_TCP_DETAIL_TOTAL_CHARS = 1600
_MAX_REPORT_BYTES = 65_536
_REPORT_TRUNCATION_NOTICE = "\n... [REPORT TRUNCATED TO 65536 UTF-8 BYTES]\n"

# Actual Linux x86_64 errno values for network-unreachable denial
LINUX_ENETUNREACH = 101
LINUX_EHOSTUNREACH = 113
LINUX_BLOCKED_ERRNOS = frozenset({LINUX_ENETUNREACH, LINUX_EHOSTUNREACH})

# Bounded list of stable public IPv4 literals for direct TCP egress verification (no DNS)
DIRECT_TCP_TEST_IPS: tuple[str, ...] = ("1.1.1.1", "8.8.8.8", "9.9.9.9")
DIRECT_TCP_TEST_PORT: int = 443
DIRECT_TCP_TIMEOUT_SECONDS: float = 2.0


def _redact_text(text: str, token: str | None = None) -> str:
    """Redact exact token and credential-like substrings without length truncation."""
    msg = str(text or "")
    if token:
        msg = msg.replace(token, "[REDACTED]")
    msg = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", msg)
    msg = _SLASH_TOKEN_RE.sub("[REDACTED_TOKEN]", msg)
    msg = _LONG_SECRET_RE.sub("[REDACTED_SECRET]", msg)
    return msg


def _final_report_redact(
    report_text: str,
    *,
    token: str | None = None,
    preserved_identifiers: frozenset[str] = frozenset(),
) -> str:
    """Final secret scan on assembled report preserving only closed known labels/worker name."""
    msg = str(report_text or "")
    if token:
        msg = msg.replace(token, "[REDACTED]")
    msg = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", msg)
    msg = _SLASH_TOKEN_RE.sub("[REDACTED_TOKEN]", msg)

    def _mask_non_preserved(match: re.Match[str]) -> str:
        val = match.group(0)
        if val in preserved_identifiers and val != token:
            return val
        return "[REDACTED_SECRET]"

    return _LONG_SECRET_RE.sub(_mask_non_preserved, msg)


def _truncate_report_utf8_bytes(report_text: str, max_bytes: int = _MAX_REPORT_BYTES) -> str:
    """Enforce a strict UTF-8 byte limit on the report without splitting multibyte sequences."""
    encoded = report_text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8")

    notice_bytes = _REPORT_TRUNCATION_NOTICE.encode("utf-8")
    if max_bytes <= len(notice_bytes):
        return notice_bytes[: max(0, max_bytes)].decode("utf-8", errors="ignore")

    budget = max_bytes - len(notice_bytes)
    kept_lines: list[str] = []
    used_bytes = 0
    for line in report_text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8", errors="replace"))
        if used_bytes + line_bytes > budget:
            break
        kept_lines.append(line)
        used_bytes += line_bytes

    if kept_lines:
        prefix = "".join(kept_lines).rstrip("\n")
    else:
        prefix = encoded[:budget].decode("utf-8", errors="ignore").rstrip("\n")

    truncated = f"{prefix}{_REPORT_TRUNCATION_NOTICE}"
    out_bytes = truncated.encode("utf-8")
    if len(out_bytes) > max_bytes:
        avail = max(0, max_bytes - len(notice_bytes))
        prefix = prefix.encode("utf-8")[:avail].decode("utf-8", errors="ignore")
        truncated = f"{prefix}{_REPORT_TRUNCATION_NOTICE}"
    return truncated


def sanitize_message(text: str, token: str | None = None) -> str:
    """Redact token-like substrings from any error or report text."""
    msg = _redact_text(text, token)
    return msg[:300] if len(msg) > 300 else msg


def sanitize_traceback(exc: BaseException, token: str | None = None) -> str:
    """Format and redact an unexpected exception traceback for stderr diagnostics."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    redacted = _redact_text(tb, token)
    return redacted[:4000] if len(redacted) > 4000 else redacted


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


def confirm_operator_precondition() -> bool:
    """Require explicit operator confirmation of token restrictions (not exposed by API)."""
    print(
        "[PRECONDITION] Sprites API / sprites-py==0.7.2 does not expose a token-scope introspection endpoint.\n"
        "[PRECONDITION] Confirm that the entered token is restricted to prefix='repomind-worker-' and max_sprites=1."
    )
    try:
        answer = input("Confirm token restrictions [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def download_and_verify_wheels(lock_path: Path, temp_dir: Path) -> WheelBundle:
    """Download the 19 Linux x86_64 Python 3.13 wheels on Control Plane and verify SHA-256."""
    if "SPRITES_API_TOKEN" in os.environ:
        raise RuntimeError("SPRITES_API_TOKEN must not be set in os.environ before wheel download.")
    entries = parse_lockfile(lock_path)
    if len(entries) != 19:
        raise RuntimeError(f"Expected 19 entries in lockfile, found {len(entries)}")
    wheel_dir = temp_dir / "wheels"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--only-binary=:all:",
        "--no-deps",
        "--python-version",
        "3.13",
        "--platform",
        "manylinux2014_x86_64",
        "-d",
        str(wheel_dir),
        "-r",
        str(lock_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Control-Plane wheel download failed (exit={proc.returncode}): {proc.stderr[:200]}")
    return WheelBundleManager().verify_local_wheels(wheel_dir=wheel_dir, lock_path=lock_path)


def verify_remote_sha256_output(hash_out: str, expected_shas: dict[str, str]) -> tuple[bool, str]:
    """Strictly verify remote sha256sum output: exact set equality, no duplicates, no malformed lines."""
    lines = [ln.strip() for ln in hash_out.splitlines() if ln.strip()]
    if not lines:
        return False, "Remote sha256sum produced empty output"

    actual_shas: dict[str, str] = {}
    for line in lines:
        m = _SHA256_LINE_RE.match(line)
        if not m:
            return False, f"Malformed sha256sum line: {line[:80]}"
        digest = m.group(1).lower()
        fname = Path(m.group(2).strip()).name
        if fname in actual_shas:
            return False, f"Duplicate sha256sum entry for {fname}"
        actual_shas[fname] = digest

    expected_names = set(expected_shas.keys())
    actual_names = set(actual_shas.keys())
    missing = expected_names - actual_names
    extra = actual_names - expected_names
    if missing:
        return False, f"Missing remote wheel(s): {sorted(missing)}"
    if extra:
        return False, f"Unexpected extra remote wheel(s): {sorted(extra)}"

    for fname, exp_digest in expected_shas.items():
        if actual_shas[fname] != exp_digest.lower():
            return False, f"Remote SHA-256 mismatch for {fname}"

    return True, f"Exact match for all {len(expected_shas)} wheels"


def build_egress_probe_script() -> str:
    """Return Worker-side Python probe that only marks ENETUNREACH/EHOSTUNREACH as BLOCKED_CONNECT."""
    return (
        "import errno, socket, ssl, urllib.error, urllib.request\n"
        "_NET_UNREACH_ERRNOS = {errno.ENETUNREACH, errno.EHOSTUNREACH}\n"
        "_PERM_ERRNOS = {errno.EACCES, errno.EPERM}\n"
        "try:\n"
        "    urllib.request.urlopen('https://pypi.org', timeout=3)\n"
        "    print('EGRESS_PROBE:CONNECTED')\n"
        "except urllib.error.HTTPError as e:\n"
        "    print('EGRESS_PROBE:CONNECTED_HTTP', e.code)\n"
        "    raise SystemExit(1)\n"
        "except Exception as e:\n"
        "    err = e.reason if isinstance(e, urllib.error.URLError) else e\n"
        "    if isinstance(err, ssl.SSLError):\n"
        "        print('EGRESS_PROBE:TLS_ERROR', repr(err))\n"
        "    elif isinstance(err, socket.gaierror) or 'NameResolutionError' in type(err).__name__:\n"
        "        print('EGRESS_PROBE:DNS_AMBIGUOUS', getattr(err, 'errno', None), repr(err))\n"
        "    elif isinstance(err, (socket.timeout, TimeoutError)):\n"
        "        print('EGRESS_PROBE:TIMEOUT', repr(err))\n"
        "    elif isinstance(err, ConnectionRefusedError) or (isinstance(err, OSError) and err.errno == errno.ECONNREFUSED):\n"
        "        print('EGRESS_PROBE:CONN_REFUSED', repr(err))\n"
        "    elif isinstance(err, PermissionError) or (isinstance(err, OSError) and err.errno in _PERM_ERRNOS):\n"
        "        print('EGRESS_PROBE:OS_EACCES_EPERM', getattr(err, 'errno', None), repr(err))\n"
        "    elif isinstance(err, OSError) and err.errno in _NET_UNREACH_ERRNOS:\n"
        "        print('EGRESS_PROBE:CONNECT_BLOCKED', err.errno, repr(err))\n"
        "    else:\n"
        "        print('EGRESS_PROBE:UNEXPECTED_ERROR', repr(err))\n"
        "    raise SystemExit(1)\n"
    )


def classify_egress_probe(exit_code: int, stdout: str, stderr: str, token: str | None = None) -> tuple[str, str]:
    """Strictly parse per-line probe markers and Linux ENETUNREACH/EHOSTUNREACH errno values.

    Only a single valid EGRESS_PROBE:CONNECT_BLOCKED line with Linux errno 101 or 113
    and a non-zero exit code returns 'BLOCKED_CONNECT'. Malformed, embedded, duplicated,
    contradictory, or exit-0 markers always return 'INCONCLUSIVE' (or 'CONNECTED' for HTTP/HTTPS).
    """
    combined = sanitize_message(f"{stdout}\n{stderr}".strip(), token)
    markers: list[tuple[str, str]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _PROBE_MARKER_RE.match(line)
        if m:
            markers.append((m.group(1), (m.group(2) or "").strip()))

    # Any HTTP/HTTPS connection marker is always treated as CONNECTED
    for tag, _ in markers:
        if tag in ("CONNECTED", "CONNECTED_HTTP"):
            return "CONNECTED", f"CRITICAL: Remote server reached under deny-all ({combined})"

    if len(markers) == 0:
        if exit_code == 124:
            return "INCONCLUSIVE", f"Probe timed out (inconclusive): {combined}"
        if exit_code == 127 or "not found" in combined.lower() or "no such file" in combined.lower():
            return "INCONCLUSIVE", f"Probe executable missing (exit={exit_code}): {combined}"
        return "INCONCLUSIVE", f"Missing or embedded probe marker (exit={exit_code}): {combined}"

    if len(markers) > 1:
        return "INCONCLUSIVE", f"Duplicate or contradictory probe markers ({len(markers)}): {combined}"

    tag, rest = markers[0]
    if tag == "CONNECT_BLOCKED":
        if exit_code == 0:
            return "INCONCLUSIVE", f"CONNECT_BLOCKED marker with unexpected exit_code=0: {combined}"
        m_err = _CONNECT_BLOCKED_ERRNO_RE.match(rest)
        if not m_err:
            return "INCONCLUSIVE", f"Malformed CONNECT_BLOCKED errno: {combined}"
        err_num = int(m_err.group(1))
        if err_num not in LINUX_BLOCKED_ERRNOS:
            return "INCONCLUSIVE", f"CONNECT_BLOCKED with non-Linux/invalid errno={err_num}: {combined}"
        return "BLOCKED_CONNECT", combined

    if tag == "DNS_AMBIGUOUS":
        return "INCONCLUSIVE", f"Ambiguous DNS failure (inconclusive, never PASS): {combined}"
    if tag == "CONN_REFUSED":
        return "INCONCLUSIVE", f"Connection refused (ambiguous destination/intermediary, never PASS): {combined}"
    if tag == "OS_EACCES_EPERM":
        return "INCONCLUSIVE", f"Local OS EACCES/EPERM (inconclusive, never PASS): {combined}"
    if tag == "TLS_ERROR":
        return "INCONCLUSIVE", f"TLS/SSL error (never treated as confirmed network isolation): {combined}"
    if tag == "TIMEOUT" or exit_code == 124:
        return "INCONCLUSIVE", f"Probe timed out (inconclusive): {combined}"
    if tag == "UNEXPECTED_ERROR":
        return "INCONCLUSIVE", f"Unexpected probe exception (inconclusive): {combined}"
    return "INCONCLUSIVE", f"Unknown probe marker '{tag}': {combined}"


_MAX_DIRECT_TCP_TIMEOUT_SECONDS = 15.0


def _validate_ipv4_targets(ips: tuple[str, ...]) -> tuple[str, ...]:
    """Validate that targets are a non-empty, duplicate-free tuple of canonical IPv4 literals."""
    if not isinstance(ips, (tuple, list)) or not ips:
        raise ValueError("ips must be a non-empty sequence of IPv4 literals")
    seen: set[str] = set()
    validated: list[str] = []
    for ip in ips:
        if not isinstance(ip, str):
            raise ValueError(f"IPv4 target must be a string, got {type(ip).__name__}")
        try:
            addr = ipaddress.IPv4Address(ip)
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"Invalid IPv4 literal address: {ip!r}") from exc
        if str(addr) != ip:
            raise ValueError(f"Non-canonical IPv4 literal address: {ip!r}")
        if ip in seen:
            raise ValueError(f"Duplicate IPv4 target address: {ip!r}")
        seen.add(ip)
        validated.append(ip)
    return tuple(validated)


def build_direct_tcp_probe_script(
    ips: tuple[str, ...] = DIRECT_TCP_TEST_IPS,
    port: int = DIRECT_TCP_TEST_PORT,
    timeout_seconds: float = DIRECT_TCP_TIMEOUT_SECONDS,
) -> str:
    """Return Worker-side Python probe testing raw TCP connect() to literal IPv4 addresses without DNS."""
    validated_ips = _validate_ipv4_targets(ips)
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"port must be an int in 1..65535, got {port!r}")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or timeout_seconds > _MAX_DIRECT_TCP_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be a finite number in (0, {_MAX_DIRECT_TCP_TIMEOUT_SECONDS}], got {timeout_seconds!r}"
        )
    ips_literal = repr(validated_ips)
    return (
        "import errno, ipaddress, shutil, socket, ssl, subprocess, time\n"
        f"_TARGETS = {ips_literal}\n"
        f"_PORT = {port}\n"
        f"_TIMEOUT = {float(timeout_seconds)}\n"
        "_NET_UNREACH_ERRNOS = {errno.ENETUNREACH, errno.EHOSTUNREACH}\n"
        "_PERM_ERRNOS = {errno.EACCES, errno.EPERM}\n"
        "_t_all = time.monotonic()\n"
        "any_failed = False\n"
        "for _ip in _TARGETS:\n"
        "    _t0 = time.monotonic()\n"
        "    sock = None\n"
        "    try:\n"
        "        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "        sock.settimeout(_TIMEOUT)\n"
        "        sock.connect((_ip, _PORT))\n"
        "        _ms = round((time.monotonic() - _t0) * 1000.0, 2)\n"
        "        _lp = 0\n"
        "        try:\n"
        "            _lp = int(sock.getsockname()[1])\n"
        "        except Exception:\n"
        "            pass\n"
        "        print('DIRECT_TCP_PROBE:CONNECTED', _ip, _PORT, f'ms={_ms:.2f}', f'lport={_lp}')\n"
        "    except Exception as err:\n"
        "        any_failed = True\n"
        "        _ms = round((time.monotonic() - _t0) * 1000.0, 2)\n"
        "        _eno = getattr(err, 'errno', None)\n"
        "        if isinstance(err, ssl.SSLError):\n"
        "            print('DIRECT_TCP_PROBE:TLS_ERROR', _ip, _PORT, f'ms={_ms:.2f}', repr(err))\n"
        "        elif isinstance(err, socket.gaierror):\n"
        "            print('DIRECT_TCP_PROBE:DNS_UNEXPECTED', _ip, _PORT, _eno, f'ms={_ms:.2f}', repr(err))\n"
        "        elif isinstance(err, (socket.timeout, TimeoutError)):\n"
        "            print('DIRECT_TCP_PROBE:TIMEOUT', _ip, _PORT, f'ms={_ms:.2f}', repr(err))\n"
        "        elif isinstance(err, ConnectionRefusedError) or (isinstance(err, OSError) and _eno == errno.ECONNREFUSED):\n"
        "            print('DIRECT_TCP_PROBE:CONN_REFUSED', _ip, _PORT, _eno or 0, f'ms={_ms:.2f}', repr(err))\n"
        "        elif isinstance(err, PermissionError) or (isinstance(err, OSError) and _eno in _PERM_ERRNOS):\n"
        "            print('DIRECT_TCP_PROBE:OS_EACCES_EPERM', _ip, _PORT, _eno or 0, f'ms={_ms:.2f}', repr(err))\n"
        "        elif isinstance(err, OSError) and _eno in _NET_UNREACH_ERRNOS:\n"
        "            print('DIRECT_TCP_PROBE:CONNECT_BLOCKED', _ip, _PORT, _eno, f'ms={_ms:.2f}', repr(err))\n"
        "        else:\n"
        "            print('DIRECT_TCP_PROBE:UNEXPECTED_ERROR', _ip, _PORT, f'ms={_ms:.2f}', repr(err))\n"
        "    finally:\n"
        "        if sock is not None:\n"
        "            try:\n"
        "                sock.close()\n"
        "            except Exception:\n"
        "                pass\n"
        "_total_ms = round((time.monotonic() - _t_all) * 1000.0, 2)\n"
        "print('DIRECT_TCP_PROBE:TOTAL', f'ms={_total_ms:.2f}', f'targets={len(_TARGETS)}')\n"
        "_rsum = 'missing'\n"
        "try:\n"
        "    with open('/etc/resolv.conf', 'r', encoding='utf-8', errors='replace') as _f:\n"
        "        _ns = []\n"
        "        for _ln in _f.read(4096).splitlines():\n"
        "            _p = _ln.split('#', 1)[0].strip().split()\n"
        "            if len(_p) >= 2 and _p[0].lower() == 'nameserver':\n"
        "                try:\n"
        "                    _a = ipaddress.ip_address(_p[1])\n"
        "                    _ns.append('loopback' if _a.is_loopback else ('private' if _a.is_private else 'public'))\n"
        "                except ValueError:\n"
        "                    _ns.append('invalid')\n"
        "        _rsum = f'ns_count={len(_ns)}({\",\".join(_ns[:4])})' if _ns else 'ns_count=0'\n"
        "except Exception:\n"
        "    pass\n"
        "_rt = 'unavailable'\n"
        "if shutil.which('ip'):\n"
        "    try:\n"
        "        _p = subprocess.run(['ip', 'route', 'show', 'default'], capture_output=True, text=True, timeout=1.0, check=False)\n"
        "        _toks = _p.stdout.strip().split()\n"
        "        _dev = _toks[_toks.index('dev') + 1] if 'dev' in _toks and _toks.index('dev') + 1 < len(_toks) else 'none'\n"
        "        _rt = f'default_dev={_dev}' if _p.returncode == 0 else f'exit={_p.returncode}'\n"
        "    except Exception:\n"
        "        _rt = 'error'\n"
        "print(f'DIRECT_TCP_META:SUMMARY resolv={_rsum} route={_rt}'[:240])\n"
        "if any_failed:\n"
        "    raise SystemExit(1)\n"
    )


def _extract_timing_ms(tokens: list[str], *, max_ms: float = 60_000.0) -> tuple[bool, float | None]:
    """Validate ms=<float> field; reject NaN, inf, negative, duplicate, or out-of-range timings."""
    found: float | None = None
    for tok in tokens:
        if not tok.startswith("ms="):
            continue
        if found is not None:
            return False, None
        raw = tok[3:]
        try:
            val = float(raw)
        except ValueError:
            return False, None
        if not math.isfinite(val) or val < 0.0 or val > max_ms:
            return False, None
        found = val
    return True, found


def _extract_targets_count(tokens: list[str]) -> int | None:
    """Validate targets=<int> field on TOTAL summary line."""
    found: int | None = None
    for tok in tokens:
        if not tok.startswith("targets="):
            continue
        if found is not None:
            return None
        raw = tok[8:]
        if not raw.isdigit():
            return None
        found = int(raw)
    return found


def _format_bounded_tcp_detail(stdout: str, stderr: str, token: str | None = None) -> str:
    """Redact and bound TCP diagnostic output while preserving structured marker/TOTAL/META lines."""
    raw_lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    marker_lines: list[str] = []
    other_lines: list[str] = []
    for ln in raw_lines:
        if _TCP_PROBE_MARKER_RE.match(ln) or _TCP_META_LINE_RE.match(ln):
            marker_lines.append(_redact_text(ln, token)[:_MAX_TCP_DETAIL_LINE_CHARS])
        else:
            other_lines.append(_redact_text(ln, token)[:_MAX_TCP_DETAIL_LINE_CHARS])

    if stderr.strip():
        for err_ln in stderr.splitlines():
            s = err_ln.strip()
            if s:
                other_lines.append(f"[stderr] {_redact_text(s, token)[:_MAX_TCP_DETAIL_LINE_CHARS]}")

    # Prioritize critical/summary marker lines so TOTAL and META near the end are never clipped out
    def _marker_priority(line: str) -> tuple[int, str]:
        if line.startswith("DIRECT_TCP_PROBE:CONNECTED"):
            return (0, line)
        if line.startswith("DIRECT_TCP_PROBE:TOTAL"):
            return (2, line)
        if line.startswith("DIRECT_TCP_META:SUMMARY"):
            return (3, line)
        return (1, line)

    ordered_markers = sorted(marker_lines, key=_marker_priority)
    selected: list[str] = []
    used_chars = 0
    for candidate in ordered_markers + other_lines:
        if len(selected) >= _MAX_TCP_DETAIL_LINES:
            break
        added = len(candidate) + (1 if selected else 0)
        if used_chars + added > _MAX_TCP_DETAIL_TOTAL_CHARS:
            continue
        selected.append(candidate)
        used_chars += added
    return "\n".join(selected)[:_MAX_TCP_DETAIL_TOTAL_CHARS]


def classify_direct_tcp_probe(
    exit_code: int,
    stdout: str,
    stderr: str,
    expected_ips: tuple[str, ...] = DIRECT_TCP_TEST_IPS,
    expected_port: int = DIRECT_TCP_TEST_PORT,
    token: str | None = None,
) -> tuple[str, str]:
    """Strictly classify per-line direct TCP probe markers without DNS.

    - Any ``DIRECT_TCP_PROBE:CONNECTED`` line immediately returns ``CONNECTED``.
    - ``BLOCKED_CONNECT`` is returned ONLY when ``exit_code != 0``, ``stderr`` is empty,
      every non-empty ``stdout`` line is a valid marker, every expected IP has exactly
      one ``DIRECT_TCP_PROBE:CONNECT_BLOCKED`` line with matching ``expected_port`` and
      Linux errno 101 (ENETUNREACH) or 113 (EHOSTUNREACH), and no extra markers exist.
    - Any unexpected stdout line, non-empty stderr, wrong port, invalid IP, duplicate/missing
      marker, timeout, ECONNREFUSED, EACCES/EPERM, or missing executable returns ``INCONCLUSIVE``.
    """
    validated_ips = _validate_ipv4_targets(expected_ips)
    if (
        isinstance(expected_port, bool)
        or not isinstance(expected_port, int)
        or expected_port != DIRECT_TCP_TEST_PORT
    ):
        raise ValueError(f"expected_port must be fixed to {DIRECT_TCP_TEST_PORT}, got {expected_port!r}")

    combined = _format_bounded_tcp_detail(stdout, stderr, token)
    markers: list[tuple[str, str]] = []
    meta_lines: list[str] = []
    unexpected_lines: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _TCP_PROBE_MARKER_RE.match(line)
        if m:
            markers.append((m.group(1), (m.group(2) or "").strip()))
        else:
            m_meta = _TCP_META_LINE_RE.match(line)
            if m_meta and len(line) <= 256:
                meta_lines.append((m_meta.group(1) or "").strip())
            else:
                unexpected_lines.append(line)

    # A successful TCP connection to even one target must ALWAYS be treated as CONNECTED
    for tag, _ in markers:
        if tag == "CONNECTED":
            return "CONNECTED", f"CRITICAL: Direct TCP connection succeeded under deny-all ({combined})"

    if stderr.strip():
        return "INCONCLUSIVE", f"Direct TCP probe produced unexpected stderr (inconclusive): {combined}"

    if unexpected_lines or len(meta_lines) > 1:
        return "INCONCLUSIVE", f"Unexpected non-marker stdout line(s) in direct TCP probe: {combined}"

    if len(markers) == 0:
        if exit_code == 124:
            return "INCONCLUSIVE", f"Direct TCP probe timed out (inconclusive): {combined}"
        if exit_code == 127 or "not found" in combined.lower() or "no such file" in combined.lower():
            return "INCONCLUSIVE", f"Direct TCP probe executable missing (exit={exit_code}): {combined}"
        return "INCONCLUSIVE", f"Missing or embedded direct TCP probe marker (exit={exit_code}): {combined}"

    if exit_code == 0:
        return "INCONCLUSIVE", f"Direct TCP probe exited 0 without CONNECTED marker: {combined}"

    expected_set = set(validated_ips)
    per_ip_blocked: dict[str, int] = {}
    saw_total = False
    for tag, rest in markers:
        parts = rest.split()
        if tag == "TOTAL":
            if saw_total:
                return "INCONCLUSIVE", f"Duplicate TCP TOTAL summary line: {combined}"
            if len(parts) != 2:
                return "INCONCLUSIVE", f"Malformed TCP TOTAL summary line: {combined}"
            ok_ms, total_ms = _extract_timing_ms(parts, max_ms=180_000.0)
            targets_val = _extract_targets_count(parts)
            if not ok_ms or total_ms is None or targets_val != len(validated_ips):
                return "INCONCLUSIVE", f"Invalid timing or targets count in TCP TOTAL summary line: {combined}"
            saw_total = True
            continue
        if tag == "CONNECT_BLOCKED":
            # Format: <ip> <port> <errno> ms=<float> [<repr...>]
            if len(parts) < 4 or not parts[1].isdigit() or not parts[2].isdigit():
                return "INCONCLUSIVE", f"Malformed TCP CONNECT_BLOCKED marker: {combined}"
            ip_val = parts[0]
            try:
                addr = ipaddress.IPv4Address(ip_val)
            except ipaddress.AddressValueError:
                return "INCONCLUSIVE", f"Invalid IPv4 literal '{ip_val}' in TCP CONNECT_BLOCKED marker: {combined}"
            if str(addr) != ip_val:
                return "INCONCLUSIVE", f"Non-canonical IPv4 literal '{ip_val}' in TCP CONNECT_BLOCKED marker: {combined}"
            ok_ms, per_ms = _extract_timing_ms(parts[3:])
            if not ok_ms or per_ms is None:
                return "INCONCLUSIVE", f"Missing or invalid timing value in TCP CONNECT_BLOCKED marker: {combined}"
            port_num = int(parts[1])
            err_num = int(parts[2])
            if ip_val not in expected_set:
                return "INCONCLUSIVE", f"Unexpected IP '{ip_val}' in TCP CONNECT_BLOCKED marker: {combined}"
            if port_num != expected_port:
                return "INCONCLUSIVE", f"Unexpected port {port_num} (expected {expected_port}) in TCP CONNECT_BLOCKED: {combined}"
            if err_num not in LINUX_BLOCKED_ERRNOS:
                return "INCONCLUSIVE", f"TCP CONNECT_BLOCKED with non-Linux/invalid errno={err_num}: {combined}"
            if ip_val in per_ip_blocked:
                return "INCONCLUSIVE", f"Duplicate TCP probe marker for {ip_val}: {combined}"
            per_ip_blocked[ip_val] = err_num
        elif tag in ("TIMEOUT", "CONN_REFUSED", "OS_EACCES_EPERM", "TLS_ERROR", "DNS_UNEXPECTED", "UNEXPECTED_ERROR"):
            ok_ms, _ = _extract_timing_ms(parts[2:])
            if not ok_ms:
                return "INCONCLUSIVE", f"Invalid timing value in direct TCP probe {tag}: {combined}"
            return "INCONCLUSIVE", f"Direct TCP probe {tag} (inconclusive, never PASS): {combined}"
        else:
            return "INCONCLUSIVE", f"Unknown direct TCP probe marker '{tag}': {combined}"

    if not saw_total:
        return "INCONCLUSIVE", f"Missing DIRECT_TCP_PROBE:TOTAL summary marker: {combined}"

    if set(per_ip_blocked.keys()) != expected_set:
        missing = sorted(expected_set - set(per_ip_blocked.keys()))
        return "INCONCLUSIVE", f"Incomplete direct TCP probe results (missing {missing}): {combined}"

    return "BLOCKED_CONNECT", combined


async def run_d5_4_smoke(
    *,
    token: str,
    bundle: WheelBundle,
    adapter: SpritesClientProtocol | None = None,
    sprite_name: str | None = None,
    report_path: Path | None = None,
    limits: SandboxLimits | None = None,
) -> int:
    """Execute one authorized Path A live smoke test and write STAGE_D5_4_LIVE_SMOKE_REPORT.md."""
    cfg = limits or SandboxLimits()
    target_name = sprite_name or f"repomind-worker-smoke-{uuid.uuid4().hex[:8]}"
    if not WORKER_NAME_PATTERN.match(target_name) or not target_name.startswith("repomind-worker-smoke-"):
        print(f"[ERROR] Invalid target sprite name: {target_name}", file=sys.stderr)
        return 2

    # Pass token directly to SpritesPyAdapter in memory; never store in os.environ
    client: SpritesClientProtocol = adapter if adapter is not None else SpritesPyAdapter(token=token)
    out_report = report_path or (_REPO_ROOT / "docs" / "STAGE_D5_4_LIVE_SMOKE_REPORT.md")

    run_id = uuid.uuid4().hex[:12]
    started_at_utc = datetime.now(UTC).isoformat()

    def _safe_stderr_print(msg: str) -> None:
        """Best-effort stderr logging; never raise or interrupt Worker cleanup."""
        try:
            print(msg, file=sys.stderr)
        except Exception:
            pass

    def _log_stage(stage: str) -> None:
        _safe_stderr_print(f"[D5.5 run={run_id}] stage={stage} sprite={target_name}")

    timings: dict[str, float] = {}
    t_start = time.monotonic()
    deadline = t_start + float(cfg.job_timeout_seconds)
    create_attempted = False
    destroyed_and_verified = False
    policy_verified = False
    remote_hashes_ok = False
    offline_install_ok = False
    tool_versions_text = ""
    guest_policy_status = "NOT_RUN"
    guest_policy_detail = ""
    dns_rcode_status = "NOT_RUN"
    dns_rcode_detail = ""
    egress_status = "NOT_RUN"
    egress_detail = ""
    tcp_egress_status = "NOT_RUN"
    tcp_egress_detail = ""
    error_notes: list[str] = []
    exception_trace: str | None = None
    interrupted = False
    verdict = "BLOCKED"

    class _SmokeAbort(Exception):
        """Internal flow-control exception to ensure single exit after finally cleanup."""

    def _remaining(cap: int) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Shared {cfg.job_timeout_seconds}s deadline exceeded")
        return min(float(cap), rem)

    _log_stage("start")
    try:
        # Preflight: ensure 0 existing repomind-worker-* Sprites (max_sprites=1)
        _log_stage("preflight_list")
        t0 = time.monotonic()
        existing = await asyncio.wait_for(
            client.list_sprites(prefix=WORKER_NAME_PREFIX),
            timeout=_remaining(cfg.policy_timeout_seconds),
        )
        timings["preflight_list"] = round(time.monotonic() - t0, 3)
        if existing:
            names = [e.get("name") for e in existing]
            error_notes.append(f"Preflight aborted: existing worker(s) found: {names}")
            print(f"[PREFLIGHT] ABORT: {error_notes[-1]}", file=sys.stderr)
            raise _SmokeAbort()

        # 1. Create exactly one Worker Sprite (single attempt; never retry ambiguous outcome)
        _log_stage("create_sprite")
        t0 = time.monotonic()
        create_attempted = True
        await asyncio.wait_for(
            client.create_sprite(target_name),
            timeout=_remaining(cfg.create_timeout_seconds),
        )
        timings["create_sprite"] = round(time.monotonic() - t0, 3)

        # 2-3. Apply & verify deny-all policy BEFORE uploading any files
        _log_stage("apply_and_verify_policy")
        t0 = time.monotonic()
        expected_rules = [dict(r) for r in DENY_ALL_EGRESS_RULES]
        await asyncio.wait_for(
            client.set_network_policy(target_name, expected_rules),
            timeout=_remaining(cfg.policy_timeout_seconds),
        )
        actual_rules = await asyncio.wait_for(
            client.get_network_policy(target_name),
            timeout=_remaining(cfg.policy_timeout_seconds),
        )
        timings["apply_and_verify_policy"] = round(time.monotonic() - t0, 3)
        if actual_rules != expected_rules:
            error_notes.append(f"Policy mismatch: expected={expected_rules}, actual={actual_rules}")
            raise _SmokeAbort()
        policy_verified = True

        # 4. Upload 19 SHA-256-verified wheels to /home/sprite/.repomind-wheels
        _log_stage("upload_wheels")
        t0 = time.monotonic()
        wheel_mgr = WheelBundleManager()
        uploaded_count = await asyncio.wait_for(
            wheel_mgr.upload_verified_wheels(
                client=client,
                sprite_name=target_name,
                bundle=bundle,
                policy_verified=policy_verified,
            ),
            timeout=_remaining(cfg.transfer_timeout_seconds),
        )
        timings["upload_wheels"] = round(time.monotonic() - t0, 3)
        if uploaded_count != len(bundle.wheels):
            error_notes.append(f"Uploaded wheel count mismatch: {uploaded_count} != {len(bundle.wheels)}")
            raise _SmokeAbort()

        # 5. Strict remote SHA-256 verification of all uploaded wheels
        _log_stage("verify_remote_hashes")
        t0 = time.monotonic()
        hash_code, hash_out, hash_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                ["sh", "-c", f"sha256sum {WORKER_WHEELS_DIR}/*.whl"],
                int(max(1, _remaining(cfg.verify_tools_timeout_seconds))),
            ),
            timeout=_remaining(cfg.verify_tools_timeout_seconds),
        )
        timings["verify_remote_hashes"] = round(time.monotonic() - t0, 3)
        if hash_code != 0:
            error_notes.append(f"Remote sha256sum failed (exit={hash_code}): {sanitize_message(hash_err, token)}")
            raise _SmokeAbort()
        expected_shas = {w.filename: w.sha256 for w in bundle.wheels}
        hashes_ok, hash_detail = verify_remote_sha256_output(hash_out, expected_shas)
        if not hashes_ok:
            error_notes.append(f"Remote hash verification failed: {hash_detail}")
            raise _SmokeAbort()
        remote_hashes_ok = True

        # 6-7. Create venv & install offline
        _log_stage("offline_install")
        t0 = time.monotonic()
        install_to = _remaining(cfg.install_timeout_seconds)
        inst_code, _, inst_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                WheelBundleManager.build_offline_install_command(),
                int(max(1, install_to)),
            ),
            timeout=install_to,
        )
        timings["offline_install"] = round(time.monotonic() - t0, 3)
        if inst_code != 0:
            error_notes.append(f"Offline pip install failed (exit={inst_code}): {sanitize_message(inst_err, token)}")
            raise _SmokeAbort()
        offline_install_ok = True

        # 8. Verify tool versions
        _log_stage("verify_tools")
        t0 = time.monotonic()
        ver_to = _remaining(cfg.verify_tools_timeout_seconds)
        ver_code, ver_out, ver_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                WheelBundleManager.build_offline_verify_command(),
                int(max(1, ver_to)),
            ),
            timeout=ver_to,
        )
        timings["verify_tools"] = round(time.monotonic() - t0, 3)
        if ver_code != 0:
            error_notes.append(f"Tool version verify failed (exit={ver_code}): {sanitize_message(ver_err, token)}")
            raise _SmokeAbort()
        tool_versions_text = ver_out.strip()

        # 8a. Read-only guest policy config visibility check (/.sprite/policy/network.json)
        _log_stage("guest_policy_check")
        t0 = time.monotonic()
        gp_to = _remaining(cfg.verify_tools_timeout_seconds)
        gp_py = build_guest_policy_probe_script()
        gp_code, gp_out, gp_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                [f"{WORKER_TOOLS_VENV}/bin/python", "-c", gp_py],
                int(max(1, gp_to)),
            ),
            timeout=gp_to,
        )
        timings["guest_policy_check"] = round(time.monotonic() - t0, 3)
        guest_policy_status, guest_policy_detail = classify_guest_policy_probe(
            gp_code, gp_out, gp_err, expected_rules=expected_rules
        )

        # 8b. Raw UDP DNS RCODE diagnostic (never sole proof of isolation)
        _log_stage("dns_rcode_probe")
        t0 = time.monotonic()
        dr_to = _remaining(cfg.verify_tools_timeout_seconds)
        dr_py = build_dns_rcode_probe_script()
        dr_code, dr_out, dr_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                [f"{WORKER_TOOLS_VENV}/bin/python", "-c", dr_py],
                int(max(1, dr_to)),
            ),
            timeout=dr_to,
        )
        timings["dns_rcode_probe"] = round(time.monotonic() - t0, 3)
        dns_rcode_status, dns_rcode_detail = classify_dns_rcode_probe(dr_code, dr_out, dr_err)

        # 9. Classified internet isolation probe (never weaken deny-all)
        _log_stage("internet_isolation_probe")
        t0 = time.monotonic()
        net_to = _remaining(cfg.verify_tools_timeout_seconds)
        probe_py = build_egress_probe_script()
        net_code, net_out, net_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                [f"{WORKER_TOOLS_VENV}/bin/python", "-c", probe_py],
                int(max(1, net_to)),
            ),
            timeout=net_to,
        )
        timings["internet_isolation_probe"] = round(time.monotonic() - t0, 3)
        egress_status, egress_detail = classify_egress_probe(net_code, net_out, net_err, token)
        if egress_status == "CONNECTED":
            error_notes.append(egress_detail)
            raise _SmokeAbort()

        # 10. Direct TCP isolation probe using literal IPs (no DNS)
        _log_stage("direct_tcp_isolation_probe")
        t0 = time.monotonic()
        tcp_to = _remaining(cfg.verify_tools_timeout_seconds)
        tcp_probe_py = build_direct_tcp_probe_script()
        tcp_code, tcp_out, tcp_err = await asyncio.wait_for(
            client.run_command(
                target_name,
                [f"{WORKER_TOOLS_VENV}/bin/python", "-c", tcp_probe_py],
                int(max(1, tcp_to)),
            ),
            timeout=tcp_to,
        )
        timings["direct_tcp_isolation_probe"] = round(time.monotonic() - t0, 3)
        tcp_egress_status, tcp_egress_detail = classify_direct_tcp_probe(
            tcp_code, tcp_out, tcp_err, token=token
        )
        if tcp_egress_status == "CONNECTED":
            error_notes.append(tcp_egress_detail)
            raise _SmokeAbort()

    except _SmokeAbort:
        pass
    except (asyncio.CancelledError, KeyboardInterrupt) as cancel_exc:
        interrupted = True
        error_notes.append(f"Execution interrupted ({type(cancel_exc).__name__}); attempting bounded cleanup.")
    except Exception as exc:
        error_notes.append(sanitize_message(f"{type(exc).__name__}: {exc}", token))
        exception_trace = sanitize_traceback(exc, token)

    finally:
        # 11-12. Single shared cleanup deadline for destroy + absence verification
        if create_attempted and not destroyed_and_verified:
            _log_stage("cleanup_and_verify")
            t0 = time.monotonic()
            cleanup_deadline = t0 + float(cfg.cleanup_timeout_seconds)

            def _cleanup_rem() -> float:
                rem = cleanup_deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Total cleanup deadline ({cfg.cleanup_timeout_seconds}s) exceeded")
                return rem

            try:
                await asyncio.shield(
                    asyncio.wait_for(client.destroy_sprite(target_name), timeout=_cleanup_rem())
                )
                post = await asyncio.shield(
                    asyncio.wait_for(client.list_sprites(prefix=target_name), timeout=_cleanup_rem())
                )
                if not any(item.get("name") == target_name for item in post):
                    destroyed_and_verified = True
                else:
                    error_notes.append(f"CLEANUP NOT CONFIRMED: {target_name} still present in list_sprites")
            except BaseException as cleanup_exc:
                error_notes.append(
                    f"CLEANUP NOT CONFIRMED for {target_name}: {sanitize_message(str(cleanup_exc), token)}"
                )
            timings["cleanup_and_verify"] = round(time.monotonic() - t0, 3)

        total_elapsed = round(time.monotonic() - t_start, 3)
        any_connected = egress_status == "CONNECTED" or tcp_egress_status == "CONNECTED"
        probe_clean = (
            not any_connected
            and (egress_status == "BLOCKED_CONNECT" or tcp_egress_status == "BLOCKED_CONNECT")
        )
        any_inconclusive = egress_status == "INCONCLUSIVE" or tcp_egress_status == "INCONCLUSIVE"
        all_hard_ok = (
            policy_verified
            and remote_hashes_ok
            and offline_install_ok
            and not any_connected
            and destroyed_and_verified
            and not error_notes
        )
        if all_hard_ok and probe_clean:
            verdict = "PASS"
        elif all_hard_ok and any_inconclusive:
            verdict = "PASS WITH CONDITIONS"
        else:
            verdict = "BLOCKED"

        sanitized_guest_detail = _redact_text(guest_policy_detail, token) if guest_policy_detail else "not run"
        sanitized_dns_rcode_detail = _redact_text(dns_rcode_detail, token) if dns_rcode_detail else "not run"
        sanitized_egress_detail = _redact_text(egress_detail, token) if egress_detail else "not run"
        sanitized_tcp_detail = _redact_text(tcp_egress_detail, token) if tcp_egress_detail else "not run"
        sanitized_tools = _redact_text(tool_versions_text, token) if tool_versions_text else "(not recorded)"
        sanitized_notes = [_redact_text(note, token) for note in error_notes]

        report_lines = [
            "# Stage D5.4 — Authorized Live Path A Smoke Test Report",
            "",
            f"**Run ID:** `{run_id}`  ",
            f"**Started At (UTC):** `{started_at_utc}`  ",
            f"**Sprite Name:** `{target_name}`  ",
            f"**Total Elapsed Time:** `{total_elapsed}s` / `{cfg.job_timeout_seconds}s` deadline  ",
            f"**Final Verdict:** **`{verdict}`**",
            "",
            "## 1. Verification Summary",
            f"- **Deny-All Policy Config Verified (Control-Plane API Read-Back):** `{policy_verified}`",
            f"- **Guest Policy Config Visibility (`/.sprite/policy/network.json`):** `{guest_policy_status}` ({sanitized_guest_detail})",
            f"- **Wheels Uploaded & Verified:** `{len(bundle.wheels)}` (`remote_hashes_ok={remote_hashes_ok}`)",
            f"- **Offline Installation (`{WORKER_TOOLS_VENV}`):** `{offline_install_ok}`",
            f"- **DNS RCODE Diagnostic (UDP, never sole proof of isolation):** `{dns_rcode_status}` ({sanitized_dns_rcode_detail})",
            f"- **Internet Isolation Probe (DNS/HTTPS):** `{egress_status}` ({sanitized_egress_detail})",
            f"- **Direct TCP Isolation Probe (IPv4/443):** `{tcp_egress_status}` ({sanitized_tcp_detail})",
            f"- **Worker Destroyed & Verified Absent:** `{destroyed_and_verified}`",
            "",
            "## 2. Verified Tool Versions",
            "```text",
            sanitized_tools,
            "```",
            "",
            "## 3. Per-Stage Timings (seconds)",
        ]
        for stage_k, stage_v in timings.items():
            report_lines.append(f"- `{stage_k}`: `{stage_v}s`")
        if sanitized_notes:
            report_lines.extend(["", "## 4. Errors & Warnings"])
            for note in sanitized_notes:
                report_lines.append(f"- {note}")

        preserved = frozenset(_KNOWN_REPORT_PRESERVED_IDENTIFIERS)
        if WORKER_NAME_PATTERN.match(target_name):
            preserved = preserved | frozenset({target_name})
        report_text = _final_report_redact(
            "\n".join(report_lines) + "\n",
            token=token,
            preserved_identifiers=preserved,
        )
        report_text = _truncate_report_utf8_bytes(report_text, _MAX_REPORT_BYTES)
        report_written = False
        report_write_error = ""
        try:
            out_report.parent.mkdir(parents=True, exist_ok=True)
            out_report.write_text(report_text, encoding="utf-8", newline="\n")
            report_written = True
        except Exception as write_exc:
            report_write_error = sanitize_message(f"{type(write_exc).__name__}: {write_exc}", token)

        if report_written:
            _safe_stderr_print(f"[D5.5 run={run_id}] Verdict: {verdict} | Report written: {out_report}")
        else:
            _safe_stderr_print(
                f"[D5.5 run={run_id}] Verdict: {verdict} | REPORT WRITE FAILED ({out_report}): {report_write_error}"
            )
        for note in sanitized_notes:
            _safe_stderr_print(f"[D5.5 run={run_id}] Error: {sanitize_message(note, token)}")
        if exception_trace:
            _safe_stderr_print(exception_trace)

    if interrupted:
        return 130
    if verdict == "PASS":
        return 0
    return 1


def main() -> int:
    if len(sys.argv) > 1:
        print("[ERROR] Passing token or arguments via CLI is forbidden.", file=sys.stderr)
        return 2

    # HIGH-01: Download and verify all 19 wheels BEFORE requesting the token (zero subprocess inheritance)
    lock_path = _REPO_ROOT / "scripts" / "requirements-worker.lock"
    token: str | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="repomind-wheels-") as tmp:
            bundle = download_and_verify_wheels(lock_path, Path(tmp))
            token = read_token_interactively()
            if not confirm_operator_precondition():
                print("[ERROR] Operator precondition not confirmed; aborting before API calls.", file=sys.stderr)
                return 2
            return asyncio.run(run_d5_4_smoke(token=token, bundle=bundle))
    except Exception as exc:
        print(f"[D5.4] ABORTED: {sanitize_message(str(exc), token)}", file=sys.stderr)
        print(sanitize_traceback(exc, token), file=sys.stderr)
        return 1
    finally:
        token = ""


if __name__ == "__main__":
    raise SystemExit(main())
