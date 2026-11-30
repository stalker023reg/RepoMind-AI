"""Read-only guest network diagnostics (Stage D5.5.5: policy read-back & raw DNS RCODE parser).

All diagnostics are strictly read-only/diagnostic:
- They do not modify deny-all rules or allow outbound traffic.
- They do not alter Stage D verdict rules (`PASS` / `PASS WITH CONDITIONS` / `BLOCKED`).
- `DNS_REFUSED`, `DNS_SERVFAIL`, `DNS_TIMEOUT`, and `GUEST_POLICY_MATCH` are never treated
  alone as proof of universal packet-level network isolation.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import re
import struct
from typing import Any

MAX_DNS_PACKET_BYTES = 512
MAX_DNS_NAME_LENGTH = 253
MAX_DNS_POINTER_HOPS = 16
MAX_GUEST_POLICY_BYTES = 16_384
DNS_RCODE_QUERY_TIMEOUT_SECONDS = 2.0

_GUEST_POLICY_MARKER_RE = re.compile(r"^GUEST_POLICY_PROBE:([A-Z0-9_]+)(?:\s+(.*))?$")
_DNS_RCODE_MARKER_RE = re.compile(r"^DNS_RCODE_PROBE:([A-Z0-9_]+)(?:\s+(.*))?$")

_DNS_RCODE_NAMES: dict[int, str] = {
    0: "DNS_NOERROR",
    2: "DNS_SERVFAIL",
    3: "DNS_NXDOMAIN",
    5: "DNS_REFUSED",
}


def build_guest_policy_probe_script() -> str:
    """Return a read-only Worker Python snippet inspecting /.sprite/policy/network.json via os.stat()."""
    return (
        "import base64, errno, os\n"
        "_P = '/.sprite/policy/network.json'\n"
        f"_CAP = {MAX_GUEST_POLICY_BYTES}\n"
        "def _emit_os_err(stage, err):\n"
        "    eno = getattr(err, 'errno', None)\n"
        "    if eno == errno.ENOENT:\n"
        "        print('GUEST_POLICY_PROBE:UNAVAILABLE', f'{stage}:ENOENT')\n"
        "    elif eno == errno.EACCES:\n"
        "        print('GUEST_POLICY_PROBE:UNAVAILABLE', f'{stage}:EACCES')\n"
        "    elif eno == errno.EPERM:\n"
        "        print('GUEST_POLICY_PROBE:UNAVAILABLE', f'{stage}:EPERM')\n"
        "    else:\n"
        "        print('GUEST_POLICY_PROBE:UNAVAILABLE', f'{stage}:OS_ERROR', eno, type(err).__name__)\n"
        "try:\n"
        "    os.stat(_P)\n"
        "except OSError as err:\n"
        "    _emit_os_err('stat', err)\n"
        "else:\n"
        "    try:\n"
        "        with open(_P, 'rb') as f:\n"
        "            raw = f.read(_CAP + 1)\n"
        "        if len(raw) > _CAP:\n"
        "            print('GUEST_POLICY_PROBE:MALFORMED oversized')\n"
        "        else:\n"
        "            print('GUEST_POLICY_PROBE:JSON', base64.b64encode(raw).decode('ascii'))\n"
        "    except OSError as err:\n"
        "        _emit_os_err('open', err)\n"
        "    except Exception as err:\n"
        "        print('GUEST_POLICY_PROBE:UNAVAILABLE', type(err).__name__)\n"
    )


_ALLOWED_POLICY_KEYS = frozenset({"domain", "action", "include"})
_ALLOWED_POLICY_ACTIONS = frozenset({"allow", "deny"})


class _DuplicateJSONKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise _DuplicateJSONKeyError(f"Duplicate JSON key: {key!r}")
        obj[key] = val
    return obj


def _normalize_policy_rules(raw_rules: Any) -> list[dict[str, str]] | None:
    if not isinstance(raw_rules, list):
        return None
    normalized: list[dict[str, str]] = []
    for item in raw_rules:
        if not isinstance(item, dict) or not item:
            return None
        extra_keys = set(item.keys()) - _ALLOWED_POLICY_KEYS
        if extra_keys:
            return None
        rule: dict[str, str] = {}
        for key, val in item.items():
            if not isinstance(val, str) or not val:
                return None
            if key == "action" and val not in _ALLOWED_POLICY_ACTIONS:
                return None
            rule[key] = val
        normalized.append(rule)
    return normalized


def classify_guest_policy_probe(
    exit_code: int,
    stdout: str,
    stderr: str,
    expected_rules: list[dict[str, str]] | tuple[dict[str, str], ...],
) -> tuple[str, str]:
    """Classify read-only guest /.sprite/policy/network.json check (config visibility only)."""
    if stderr.strip():
        return "GUEST_POLICY_UNAVAILABLE", f"Guest policy probe stderr: {stderr.strip()[:200]}"
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return "GUEST_POLICY_UNAVAILABLE", f"Guest policy probe produced no output (exit={exit_code})"
    if len(lines) > 1:
        return "GUEST_POLICY_MALFORMED", "Guest policy probe produced unexpected multiple lines"

    m = _GUEST_POLICY_MARKER_RE.match(lines[0])
    if not m:
        return "GUEST_POLICY_MALFORMED", f"Unrecognized guest policy output: {lines[0][:120]}"

    tag = m.group(1)
    rest = (m.group(2) or "").strip()
    if tag == "UNAVAILABLE":
        return "GUEST_POLICY_UNAVAILABLE", f"Guest policy unavailable: {rest[:160]}"
    if tag == "MALFORMED":
        return "GUEST_POLICY_MALFORMED", f"Guest policy malformed: {rest[:160]}"
    if tag != "JSON" or not rest:
        return "GUEST_POLICY_MALFORMED", f"Invalid guest policy marker tag '{tag}'"

    try:
        raw = base64.b64decode(rest.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        return "GUEST_POLICY_MALFORMED", "Guest policy base64 decode failed"
    if len(raw) > MAX_GUEST_POLICY_BYTES:
        return "GUEST_POLICY_MALFORMED", "Guest policy JSON exceeds bounded size"

    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
    except (_DuplicateJSONKeyError, UnicodeDecodeError, json.JSONDecodeError):
        return "GUEST_POLICY_MALFORMED", "Guest policy JSON parse failed"
    if not isinstance(parsed, dict) or "rules" not in parsed:
        return "GUEST_POLICY_MALFORMED", "Guest policy JSON missing 'rules' list"

    norm_actual = _normalize_policy_rules(parsed.get("rules"))
    norm_expected = _normalize_policy_rules([dict(r) for r in expected_rules])
    if norm_actual is None or norm_expected is None:
        return "GUEST_POLICY_MALFORMED", "Guest policy contains invalid rule structure"

    if exit_code != 0:
        return "GUEST_POLICY_MALFORMED", f"Guest policy probe exited non-zero (exit={exit_code})"

    if norm_actual == norm_expected:
        return (
            "GUEST_POLICY_MATCH",
            "/.sprite/policy/network.json matches deny-all rules (config visibility only, not packet enforcement)",
        )
    return "GUEST_POLICY_MISMATCH", f"/.sprite/policy/network.json mismatch: got {len(norm_actual)} rule(s)"


def parse_resolv_conf_nameservers(content: str) -> list[str]:
    """Extract unique valid IPv4/IPv6 nameserver addresses from /etc/resolv.conf content."""
    servers: list[str] = []
    seen: set[str] = set()
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0].lower() == "nameserver":
            candidate = parts[1].strip()
            try:
                canonical = str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
            if canonical not in seen:
                seen.add(canonical)
                servers.append(canonical)
    return servers


def _encode_dns_name(qname: str) -> bytes:
    cleaned = qname.strip().rstrip(".")
    if not cleaned or len(cleaned) > MAX_DNS_NAME_LENGTH:
        raise ValueError(f"Invalid DNS name: {qname!r}")
    out = bytearray()
    for label in cleaned.split("."):
        encoded = label.encode("ascii")
        if not (1 <= len(encoded) <= 63):
            raise ValueError(f"Invalid DNS label length in {qname!r}")
        out.append(len(encoded))
        out.extend(encoded)
    out.append(0)
    return bytes(out)


def build_dns_query_packet(
    qname: str = "pypi.org",
    txid: int = 0x1234,
    *,
    qtype: int = 1,
    qclass: int = 1,
) -> bytes:
    """Build a minimal standard UDP DNS query packet without third-party dependencies."""
    if not (0 <= txid <= 0xFFFF):
        raise ValueError(f"txid out of 16-bit range: {txid}")
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    question = _encode_dns_name(qname) + struct.pack("!HH", qtype, qclass)
    return header + question


def decode_dns_name(packet: bytes, offset: int) -> tuple[str, int]:
    """Decode an RFC 1035 domain name strictly validating bounds and compression pointers."""
    if offset < 0 or offset >= len(packet):
        raise ValueError("DNS name offset out of bounds")

    labels: list[str] = []
    visited: set[int] = set()
    cur = offset
    end_offset: int | None = None
    total_len = 0
    hops = 0

    while True:
        if cur >= len(packet):
            raise ValueError("Truncated DNS name")
        length = packet[cur]
        if length == 0:
            if end_offset is None:
                end_offset = cur + 1
            break

        tag_bits = length & 0xC0
        if tag_bits == 0xC0:
            if cur + 1 >= len(packet):
                raise ValueError("Truncated DNS compression pointer")
            ptr = ((length & 0x3F) << 8) | packet[cur + 1]
            if ptr < 12 or ptr >= len(packet) or ptr in visited:
                raise ValueError("Malformed or cyclic DNS compression pointer")
            visited.add(cur)
            hops += 1
            if hops > MAX_DNS_POINTER_HOPS:
                raise ValueError("Exceeded DNS compression pointer hop limit")
            if end_offset is None:
                end_offset = cur + 2
            cur = ptr
        elif tag_bits == 0:
            cur += 1
            if cur + length > len(packet):
                raise ValueError("Truncated DNS label")
            try:
                label = packet[cur : cur + length].decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError("Non-ASCII DNS label") from exc
            total_len += length + (1 if labels else 0)
            if total_len > MAX_DNS_NAME_LENGTH:
                raise ValueError("DNS name exceeds maximum length")
            labels.append(label)
            cur += length
        else:
            raise ValueError(f"Unsupported DNS label type bits: {tag_bits:#x}")

    if end_offset is None:
        raise ValueError("Compressed DNS name did not terminate")
    return ".".join(labels), end_offset


def parse_dns_response_packet(
    packet: bytes,
    *,
    expected_txid: int,
    expected_qname: str = "pypi.org",
    expected_qtype: int = 1,
    expected_qclass: int = 1,
) -> tuple[int, str]:
    """Strictly validate a UDP DNS response packet and return (rcode, summary)."""
    if not isinstance(packet, (bytes, bytearray)):
        raise TypeError("DNS packet must be bytes")
    pkt = bytes(packet)
    if len(pkt) < 12:
        raise ValueError(f"Truncated DNS header ({len(pkt)} bytes)")
    if len(pkt) > MAX_DNS_PACKET_BYTES:
        raise ValueError(f"Oversized DNS packet ({len(pkt)} > {MAX_DNS_PACKET_BYTES} bytes)")

    txid, flags, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", pkt[:12])
    if txid != expected_txid:
        raise ValueError(f"Mismatched DNS txid: got {txid:#06x}, expected {expected_txid:#06x}")

    qr = (flags >> 15) & 1
    if qr != 1:
        raise ValueError("DNS QR bit is not set (packet is not a response)")

    opcode = (flags >> 11) & 0xF
    if opcode != 0:
        raise ValueError(f"Unexpected DNS opcode: {opcode}")

    tc = (flags >> 9) & 1
    if tc != 0:
        raise ValueError("Truncated DNS response (TC=1)")

    if qdcount != 1:
        raise ValueError(f"Unexpected DNS question count: {qdcount}")

    qname, pos = decode_dns_name(pkt, 12)
    if pos + 4 > len(pkt):
        raise ValueError("Truncated DNS question section")
    qtype, qclass = struct.unpack("!HH", pkt[pos : pos + 4])
    pos += 4

    if qname.lower().rstrip(".") != expected_qname.lower().rstrip("."):
        raise ValueError(f"Mismatched DNS question name: {qname!r}")
    if qtype != expected_qtype or qclass != expected_qclass:
        raise ValueError(f"Mismatched DNS question type/class: ({qtype}, {qclass})")

    # Structurally validate any remaining resource records (bounds & compression pointers)
    for _ in range(ancount + nscount + arcount):
        if pos >= len(pkt):
            raise ValueError("Truncated DNS resource record")
        _, pos = decode_dns_name(pkt, pos)
        if pos + 10 > len(pkt):
            raise ValueError("Truncated DNS resource record header")
        _, _, _, rdlength = struct.unpack("!HHIH", pkt[pos : pos + 10])
        pos += 10
        if pos + rdlength > len(pkt):
            raise ValueError("Truncated DNS resource record rdata")
        pos += rdlength

    if pos != len(pkt):
        raise ValueError(f"Unexplained trailing bytes in DNS response ({len(pkt) - pos} bytes)")

    rcode = flags & 0xF
    return rcode, f"rcode={rcode} qd={qdcount} an={ancount}"


def build_dns_rcode_probe_script(
    qname: str = "pypi.org",
    timeout_seconds: float = DNS_RCODE_QUERY_TIMEOUT_SECONDS,
) -> str:
    """Return Worker-side pure-Python UDP DNS probe script querying /etc/resolv.conf."""
    cleaned_qname = qname.strip().rstrip(".")
    _encode_dns_name(cleaned_qname)
    return (
        "import base64, ipaddress, os, socket, struct\n"
        f"_QNAME = {cleaned_qname!r}\n"
        f"_TIMEOUT = {float(timeout_seconds)}\n"
        "_servers = []\n"
        "try:\n"
        "    with open('/etc/resolv.conf', 'r', encoding='utf-8', errors='replace') as f:\n"
        "        _rc = f.read(8192)\n"
        "    for _ln in _rc.splitlines():\n"
        "        _ln = _ln.split('#', 1)[0].split(';', 1)[0].strip()\n"
        "        _p = _ln.split()\n"
        "        if len(_p) >= 2 and _p[0].lower() == 'nameserver':\n"
        "            try:\n"
        "                _servers.append(str(ipaddress.ip_address(_p[1])))\n"
        "            except ValueError:\n"
        "                pass\n"
        "except FileNotFoundError:\n"
        "    print('DNS_RCODE_PROBE:RESOLV_MISSING')\n"
        "    raise SystemExit(0)\n"
        "except Exception as e:\n"
        "    print('DNS_RCODE_PROBE:RESOLV_INVALID', repr(e))\n"
        "    raise SystemExit(0)\n"
        "if not _servers:\n"
        "    print('DNS_RCODE_PROBE:RESOLV_INVALID no_valid_nameserver')\n"
        "    raise SystemExit(0)\n"
        "_ns = _servers[0]\n"
        "_txid = int.from_bytes(os.urandom(2), 'big')\n"
        "_qn = b''.join(bytes([len(x.encode('ascii'))]) + x.encode('ascii') for x in _QNAME.split('.')) + b'\\x00'\n"
        "_pkt = struct.pack('!HHHHHH', _txid, 0x0100, 1, 0, 0, 0) + _qn + struct.pack('!HH', 1, 1)\n"
        "_af = socket.AF_INET6 if ':' in _ns else socket.AF_INET\n"
        "sock = None\n"
        "try:\n"
        "    sock = socket.socket(_af, socket.SOCK_DGRAM)\n"
        "    sock.settimeout(_TIMEOUT)\n"
        "    sock.sendto(_pkt, (_ns, 53))\n"
        "    _data, _src = sock.recvfrom(1024)\n"
        "    print('DNS_RCODE_PROBE:RESPONSE', _ns, f'{_txid:04x}', _src[0], _src[1], base64.b64encode(_data).decode('ascii'))\n"
        "except (socket.timeout, TimeoutError):\n"
        "    print('DNS_RCODE_PROBE:TIMEOUT', _ns)\n"
        "except Exception as err:\n"
        "    print('DNS_RCODE_PROBE:SOCKET_ERR', _ns, getattr(err, 'errno', None), repr(err))\n"
        "finally:\n"
        "    if sock is not None:\n"
        "        try:\n"
        "            sock.close()\n"
        "        except Exception:\n"
        "            pass\n"
    )


def classify_dns_rcode_probe(
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    expected_qname: str = "pypi.org",
) -> tuple[str, str]:
    """Strictly classify raw UDP DNS response output into DNS_REFUSED/SERVFAIL/NOERROR/NXDOMAIN/TIMEOUT/INCONCLUSIVE."""
    if stderr.strip():
        return "DNS_INCONCLUSIVE", f"DNS RCODE probe stderr: {stderr.strip()[:200]}"
    if exit_code != 0:
        return "DNS_INCONCLUSIVE", f"DNS RCODE probe failed with non-zero exit_code={exit_code}"
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return "DNS_INCONCLUSIVE", f"DNS RCODE probe produced no output (exit={exit_code})"
    if len(lines) > 1:
        return "DNS_INCONCLUSIVE", f"DNS RCODE probe produced {len(lines)} lines (expected 1)"

    m = _DNS_RCODE_MARKER_RE.match(lines[0])
    if not m:
        return "DNS_INCONCLUSIVE", f"Malformed DNS RCODE probe line: {lines[0][:120]}"

    tag = m.group(1)
    rest = (m.group(2) or "").strip()
    if tag == "TIMEOUT":
        return "DNS_TIMEOUT", f"UDP DNS query timed out ({rest[:80]})"
    if tag in ("RESOLV_MISSING", "RESOLV_INVALID", "SOCKET_ERR"):
        return "DNS_INCONCLUSIVE", f"DNS RCODE probe {tag}: {rest[:160]}"
    if tag != "RESPONSE":
        return "DNS_INCONCLUSIVE", f"Unknown DNS RCODE probe tag '{tag}'"

    parts = rest.split()
    if len(parts) != 5:
        return "DNS_INCONCLUSIVE", "Malformed DNS RESPONSE marker fields"
    ns_str, txid_hex, src_ip_str, src_port_str, b64_pkt = parts

    try:
        ns_ip = ipaddress.ip_address(ns_str)
        src_ip = ipaddress.ip_address(src_ip_str)
    except ValueError:
        return "DNS_INCONCLUSIVE", "Invalid IP address in DNS RESPONSE marker"

    if src_ip != ns_ip:
        return "DNS_INCONCLUSIVE", f"Mismatched DNS response source IP: {src_ip} != {ns_ip}"
    if not src_port_str.isdigit() or int(src_port_str) != 53:
        return "DNS_INCONCLUSIVE", f"Unexpected DNS response source port: {src_port_str}"

    try:
        expected_txid = int(txid_hex, 16)
    except ValueError:
        return "DNS_INCONCLUSIVE", "Malformed DNS txid hex"
    if not (0 <= expected_txid <= 0xFFFF):
        return "DNS_INCONCLUSIVE", "Out-of-range DNS txid"

    try:
        raw_pkt = base64.b64decode(b64_pkt.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        return "DNS_INCONCLUSIVE", "Malformed DNS response base64"

    try:
        rcode, summary = parse_dns_response_packet(
            raw_pkt,
            expected_txid=expected_txid,
            expected_qname=expected_qname,
        )
    except ValueError as exc:
        return "DNS_INCONCLUSIVE", f"Invalid DNS response packet: {exc}"

    category = _DNS_RCODE_NAMES.get(rcode, "DNS_INCONCLUSIVE")
    return category, f"{category} from {ns_ip}:53 ({summary})"
