"""Deterministic unit tests for Stage D5.5.5 safe network diagnostics (zero live API calls)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import socket
import struct
from pathlib import Path

import pytest

from repomind.sandbox import diagnostics
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.models import DENY_ALL_EGRESS_RULES, WORKER_WHEELS_DIR
from repomind.sandbox.wheels import WheelBundleManager
from scripts import run_d5_4_live_smoke


def _make_bundle(tmp_path: Path):
    wbytes = b"wheel-data"
    sha = hashlib.sha256(wbytes).hexdigest()
    lock = tmp_path / "req.lock"
    lock.write_text(f"ruff==0.17.6 --hash=sha256:{sha}\n", encoding="utf-8")
    wdir = tmp_path / "wheels"
    wdir.mkdir()
    (wdir / "ruff-0.17.6-py3-none-any.whl").write_bytes(wbytes)
    return WheelBundleManager().verify_local_wheels(wheel_dir=wdir, lock_path=lock), sha


def _build_dns_response_bytes(
    *,
    txid: int = 0x1A2B,
    qr: int = 1,
    opcode: int = 0,
    rcode: int = 5,
    qdcount: int = 1,
    qname: str = "pypi.org",
    qtype: int = 1,
    qclass: int = 1,
    extra: bytes = b"",
) -> bytes:
    flags = (qr << 15) | ((opcode & 0xF) << 11) | (rcode & 0xF)
    header = struct.pack("!HHHHHH", txid, flags, qdcount, 0, 0, 0)
    if qdcount == 0:
        return header + extra
    qname_wire = b"".join(bytes([len(p)]) + p.encode("ascii") for p in qname.split(".")) + b"\x00"
    return header + qname_wire + struct.pack("!HH", qtype, qclass) + extra


def _encode_dns_response_marker(
    raw_pkt: bytes,
    *,
    ns_ip: str = "127.0.0.1",
    txid: int = 0x1A2B,
    src_ip: str = "127.0.0.1",
    src_port: int = 53,
) -> str:
    b64 = base64.b64encode(raw_pkt).decode("ascii")
    return f"DNS_RCODE_PROBE:RESPONSE {ns_ip} {txid:04x} {src_ip} {src_port} {b64}\n"


@pytest.mark.asyncio
async def test_d5_5_5_p1_report_preserves_labels_and_worker_name_while_redacting_secrets(
    tmp_path: Path, capsys
) -> None:
    bundle, sha = _make_bundle(tmp_path)
    secret_tok = "tok_live_p1_secret_998877665544"
    other_secret = "unlisted_high_entropy_secret_value_abc123"
    worker_name = "repomind-worker-smoke-426967bd"

    client = MockSpritesClient()
    client.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    client.command_outputs["pip install"] = (0, "ok", "")
    client.command_outputs["ruff --version"] = (
        0,
        f"ruff 0.17.6\nAuthorization: Bearer {secret_tok}\nextra={other_secret}\n",
        "",
    )
    client.command_outputs["GUEST_POLICY_PROBE:JSON"] = (
        0,
        "GUEST_POLICY_PROBE:JSON "
        + base64.b64encode(json.dumps({"rules": [dict(r) for r in DENY_ALL_EGRESS_RULES]}).encode()).decode("ascii")
        + "\n",
        "",
    )
    refused_pkt = _build_dns_response_bytes(txid=0x1A2B, rcode=5)
    client.command_outputs["DNS_RCODE_PROBE:RESPONSE"] = (
        0,
        _encode_dns_response_marker(refused_pkt, txid=0x1A2B),
        "",
    )
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    client.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.20\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.30\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.40\n"
        "DIRECT_TCP_PROBE:TOTAL ms=4.10 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(loopback) route=default_dev=eth0\n",
        "",
    )

    rep = tmp_path / "p1_report.md"
    rc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok, bundle=bundle, adapter=client, sprite_name=worker_name, report_path=rep
    )
    cap = capsys.readouterr()
    text = rep.read_text(encoding="utf-8")

    assert rc == 0
    assert f"**Sprite Name:** `{worker_name}`" in text
    assert "- `internet_isolation_probe`:" in text
    assert "- `direct_tcp_isolation_probe`:" in text
    assert "- `guest_policy_check`:" in text
    assert "- `dns_rcode_probe`:" in text
    assert "GUEST_POLICY_MATCH" in text
    assert "DNS_REFUSED" in text
    assert secret_tok not in text
    assert other_secret not in text
    assert secret_tok not in cap.out
    assert secret_tok not in cap.err
    assert worker_name not in client.sprites

    # Arbitrary long secret embedded in external policy mismatch note stays redacted
    c_err = MockSpritesClient()
    c_err.corrupt_verified_policy = [{"domain": f"bad/{other_secret}", "action": "allow"}]
    rep_err = tmp_path / "p1_err.md"
    rc_err = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok, bundle=bundle, adapter=c_err, sprite_name="repomind-worker-smoke-err12345", report_path=rep_err
    )
    assert rc_err == 1
    assert other_secret not in rep_err.read_text(encoding="utf-8")
    assert "[REDACTED_SECRET]" in rep_err.read_text(encoding="utf-8")


def test_d5_5_5_p2a_guest_policy_readback_classifications(monkeypatch, capsys) -> None:
    expected = list(DENY_ALL_EGRESS_RULES)

    # Match
    valid_b64 = base64.b64encode(json.dumps({"rules": [{"domain": "*", "action": "deny"}]}).encode()).decode("ascii")
    status, _ = diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {valid_b64}\n", "", expected)
    assert status == "GUEST_POLICY_MATCH"

    # Mismatch
    allow_b64 = base64.b64encode(json.dumps({"rules": [{"domain": "*", "action": "allow"}]}).encode()).decode("ascii")
    status, _ = diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {allow_b64}\n", "", expected)
    assert status == "GUEST_POLICY_MISMATCH"

    # Unavailable (missing / empty / stderr)
    assert diagnostics.classify_guest_policy_probe(0, "GUEST_POLICY_PROBE:UNAVAILABLE missing\n", "", expected)[0] == "GUEST_POLICY_UNAVAILABLE"
    assert diagnostics.classify_guest_policy_probe(0, "", "", expected)[0] == "GUEST_POLICY_UNAVAILABLE"

    # Malformed (invalid JSON, missing rules, oversized, bad base64, extra lines)
    bad_json_b64 = base64.b64encode(b"{not-json").decode("ascii")
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {bad_json_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"
    no_rules_b64 = base64.b64encode(b'{"other": []}').decode("ascii")
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {no_rules_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"
    assert diagnostics.classify_guest_policy_probe(0, "GUEST_POLICY_PROBE:MALFORMED oversized\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"
    assert diagnostics.classify_guest_policy_probe(0, "GUEST_POLICY_PROBE:JSON !!!\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"

    # Execute build_guest_policy_probe_script locally with mocked os.stat() (read-only)
    import errno
    import os

    def _raise_enoent(_p):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(os, "stat", _raise_enoent)
    exec(compile(diagnostics.build_guest_policy_probe_script(), "<gp_enoent>", "exec"), {})
    out = capsys.readouterr().out
    status, detail = diagnostics.classify_guest_policy_probe(0, out, "", expected)
    assert status == "GUEST_POLICY_UNAVAILABLE" and "ENOENT" in detail


def test_d5_5_5_p2b_dns_rcode_all_15_validation_cases(monkeypatch, capsys) -> None:
    # 1-4: Valid REFUSED (5), SERVFAIL (2), NOERROR (0), NXDOMAIN (3)
    for rcode, expected_tag in (
        (5, "DNS_REFUSED"),
        (2, "DNS_SERVFAIL"),
        (0, "DNS_NOERROR"),
        (3, "DNS_NXDOMAIN"),
    ):
        pkt = _build_dns_response_bytes(rcode=rcode)
        line = _encode_dns_response_marker(pkt)
        assert diagnostics.classify_dns_rcode_probe(0, line, "")[0] == expected_tag

    # 5. Wrong transaction ID -> DNS_INCONCLUSIVE
    pkt_bad_tx = _build_dns_response_bytes(txid=0x9999, rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_bad_tx, txid=0x1A2B), "")[0] == "DNS_INCONCLUSIVE"

    # 6. Wrong source address -> DNS_INCONCLUSIVE
    pkt_ok = _build_dns_response_bytes(rcode=5)
    assert diagnostics.classify_dns_rcode_probe(
        0, _encode_dns_response_marker(pkt_ok, ns_ip="127.0.0.1", src_ip="8.8.8.8"), ""
    )[0] == "DNS_INCONCLUSIVE"

    # 7. Wrong source port -> DNS_INCONCLUSIVE
    assert diagnostics.classify_dns_rcode_probe(
        0, _encode_dns_response_marker(pkt_ok, src_port=5353), ""
    )[0] == "DNS_INCONCLUSIVE"

    # 8. Mismatched question (domain / qtype / qdcount) -> DNS_INCONCLUSIVE
    pkt_bad_q = _build_dns_response_bytes(qname="example.com", rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_bad_q), "")[0] == "DNS_INCONCLUSIVE"
    pkt_bad_t = _build_dns_response_bytes(qtype=28, rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_bad_t), "")[0] == "DNS_INCONCLUSIVE"
    pkt_qd0 = _build_dns_response_bytes(qdcount=0, rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_qd0), "")[0] == "DNS_INCONCLUSIVE"

    # 9. Wrong opcode -> DNS_INCONCLUSIVE
    pkt_bad_op = _build_dns_response_bytes(opcode=1, rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_bad_op), "")[0] == "DNS_INCONCLUSIVE"

    # 10. QR bit unset -> DNS_INCONCLUSIVE
    pkt_qr0 = _build_dns_response_bytes(qr=0, rcode=5)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_qr0), "")[0] == "DNS_INCONCLUSIVE"

    # 11. Truncated response -> DNS_INCONCLUSIVE
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(b"\x1a\x2b\x80\x05"), "")[0] == "DNS_INCONCLUSIVE"

    # 12. Malformed compression pointer (cyclic pointer in question at offset 12 -> 0xC0 0x0C) -> DNS_INCONCLUSIVE
    hdr = struct.pack("!HHHHHH", 0x1A2B, 0x8105, 1, 0, 0, 0)
    pkt_cycle = hdr + b"\xc0\x0c" + struct.pack("!HH", 1, 1)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_cycle), "")[0] == "DNS_INCONCLUSIVE"

    # 13. Oversized packet (> 512 bytes) -> DNS_INCONCLUSIVE
    pkt_big = _build_dns_response_bytes(rcode=5) + (b"\x00" * 520)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_big), "")[0] == "DNS_INCONCLUSIVE"

    # 14. Timeout -> DNS_TIMEOUT (via mocked UDP socket running build_dns_rcode_probe_script)
    import builtins

    orig_open = builtins.open

    def _fake_resolv_open(path, *args, **kwargs):
        if str(path) == "/etc/resolv.conf":
            return io.StringIO("nameserver 127.0.0.53\n")
        return orig_open(path, *args, **kwargs)

    class _TimeoutUDPSocket:
        def __init__(self, *args, **kwargs):
            pass

        def settimeout(self, _t):
            pass

        def sendto(self, _pkt, _addr):
            return 0

        def recvfrom(self, _sz):
            raise TimeoutError("timed out")

        def close(self):
            pass

    def _exec_probe(src: str, tag: str) -> int:
        rc = 0
        try:
            exec(compile(src, tag, "exec"), {})
        except SystemExit as exc:
            rc = int(exc.code or 0)
        return rc

    monkeypatch.setattr(builtins, "open", _fake_resolv_open)
    monkeypatch.setattr(socket, "socket", _TimeoutUDPSocket)
    rc_to = _exec_probe(diagnostics.build_dns_rcode_probe_script(), "<dns_to>")
    out_to = capsys.readouterr().out
    assert diagnostics.classify_dns_rcode_probe(rc_to, out_to, "")[0] == "DNS_TIMEOUT"

    # 15. Missing or malformed /etc/resolv.conf -> DNS_INCONCLUSIVE
    def _missing_open(path, *args, **kwargs):
        if str(path) == "/etc/resolv.conf":
            raise FileNotFoundError("/etc/resolv.conf")
        return orig_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _missing_open)
    rc_miss = _exec_probe(diagnostics.build_dns_rcode_probe_script(), "<dns_miss>")
    assert diagnostics.classify_dns_rcode_probe(rc_miss, capsys.readouterr().out, "")[0] == "DNS_INCONCLUSIVE"

    def _bad_resolv_open(path, *args, **kwargs):
        if str(path) == "/etc/resolv.conf":
            return io.StringIO("# comment only\nnameserver not-an-ip\n")
        return orig_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _bad_resolv_open)
    rc_bad = _exec_probe(diagnostics.build_dns_rcode_probe_script(), "<dns_bad>")
    assert diagnostics.classify_dns_rcode_probe(rc_bad, capsys.readouterr().out, "")[0] == "DNS_INCONCLUSIVE"


@pytest.mark.asyncio
async def test_d5_5_5_p3_p4_tcp_timing_metadata_and_verdict_preservation(monkeypatch, capsys, tmp_path: Path) -> None:
    # 1-2. Fast and slow ECONNREFUSED both remain INCONCLUSIVE
    fast_refused = (
        "DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 111 ms=0.25 ConnectionRefusedError(111)\n"
        "DIRECT_TCP_PROBE:TOTAL ms=0.30 targets=3\n"
    )
    slow_refused = (
        "DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 111 ms=1950.00 ConnectionRefusedError(111)\n"
        "DIRECT_TCP_PROBE:TOTAL ms=1950.50 targets=3\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, fast_refused, "")[0] == "INCONCLUSIVE"
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, slow_refused, "")[0] == "INCONCLUSIVE"

    # 3. Valid blocked markers + timing + bounded metadata retain BLOCKED_CONNECT
    blocked_with_meta = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.10\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.20\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.30\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.80 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(loopback) route=default_dev=eth0\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, blocked_with_meta, "")[0] == "BLOCKED_CONNECT"

    # 4. Invalid timing values are rejected as INCONCLUSIVE
    for bad_timing in (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=-1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n",
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=nan\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n",
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=abc targets=3\n",
    ):
        assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, bad_timing, "")[0] == "INCONCLUSIVE"

    # 5-6. Missing optional metadata & getsockname() failure in probe script do not break blocked execution or exceed bounds
    import builtins
    import shutil

    orig_open = builtins.open

    def _no_resolv(path, *args, **kwargs):
        if str(path) == "/etc/resolv.conf":
            raise FileNotFoundError("/etc/resolv.conf")
        return orig_open(path, *args, **kwargs)

    class _BlockedTCPSocket:
        def __init__(self, *args, **kwargs):
            pass

        def settimeout(self, _t):
            pass

        def connect(self, _addr):
            raise OSError(101, "Network is unreachable")

        def getsockname(self):
            raise OSError("not bound")

        def close(self):
            pass

    monkeypatch.setattr(builtins, "open", _no_resolv)
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(socket, "socket", _BlockedTCPSocket)

    script = run_d5_4_live_smoke.build_direct_tcp_probe_script()
    exit_code = 0
    try:
        exec(compile(script, "<tcp_meta>", "exec"), {})
    except SystemExit as exc:
        exit_code = int(exc.code or 0)
    out_meta = capsys.readouterr().out
    assert exit_code == 1
    assert "DIRECT_TCP_META:SUMMARY resolv=missing route=unavailable" in out_meta
    # Force ENETUNREACH=101 in case host is Windows (WSAENETUNREACH=10051) when checking classifier directly
    if " 101 " in out_meta:
        assert run_d5_4_live_smoke.classify_direct_tcp_probe(exit_code, out_meta, "")[0] == "BLOCKED_CONNECT"

    # P4 invariant: GUEST_POLICY_MATCH + DNS_REFUSED + ECONNREFUSED TCP still yields PASS WITH CONDITIONS (exit 1, NEVER PASS)
    monkeypatch.undo()
    bundle, sha = _make_bundle(tmp_path)
    c_p4 = MockSpritesClient()
    c_p4.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    c_p4.command_outputs["pip install"] = (0, "ok", "")
    c_p4.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
    c_p4.command_outputs["GUEST_POLICY_PROBE:JSON"] = (
        0,
        "GUEST_POLICY_PROBE:JSON "
        + base64.b64encode(json.dumps({"rules": [dict(r) for r in DENY_ALL_EGRESS_RULES]}).encode()).decode("ascii")
        + "\n",
        "",
    )
    c_p4.command_outputs["DNS_RCODE_PROBE:RESPONSE"] = (
        0,
        _encode_dns_response_marker(_build_dns_response_bytes(rcode=5)),
        "",
    )
    c_p4.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_p4.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (1, slow_refused, "")
    rep_p4 = tmp_path / "p4_report.md"
    rc_p4 = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_p4, sprite_name="repomind-worker-smoke-p40001", report_path=rep_p4
    )
    assert rc_p4 == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in rep_p4.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_d5_5_5_1_strict_remediation_cases(tmp_path: Path) -> None:
    expected = list(DENY_ALL_EGRESS_RULES)

    # HIGH-01: Guest policy strict normalization, duplicate keys, unknown keys, non-zero exit
    def _b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    # Extra rule key -> MALFORMED
    extra_key_b64 = _b64('{"rules": [{"domain": "*", "action": "deny", "extra": "x"}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {extra_key_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"

    # Duplicate JSON key -> MALFORMED
    dup_key_b64 = _b64('{"rules": [{"domain": "*", "domain": "allowed.example", "action": "deny"}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {dup_key_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"

    # Non-string / null / invalid action values -> MALFORMED
    bad_val_b64 = _b64('{"rules": [{"domain": "*", "action": 123}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {bad_val_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"
    null_val_b64 = _b64('{"rules": [{"domain": "*", "action": null}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {null_val_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"
    empty_rule_b64 = _b64('{"rules": [{}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {empty_rule_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"

    # Valid exact deny-all with exit 0 -> MATCH; same marker with non-zero exit -> MALFORMED (never MATCH)
    valid_match_b64 = _b64('{"rules": [{"domain": "*", "action": "deny"}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {valid_match_b64}\n", "", expected)[0] == "GUEST_POLICY_MATCH"
    assert diagnostics.classify_guest_policy_probe(1, f"GUEST_POLICY_PROBE:JSON {valid_match_b64}\n", "", expected)[0] == "GUEST_POLICY_MALFORMED"

    # Valid different rules with exit 0 -> MISMATCH
    mismatch_b64 = _b64('{"rules": [{"domain": "*", "action": "allow"}]}')
    assert diagnostics.classify_guest_policy_probe(0, f"GUEST_POLICY_PROBE:JSON {mismatch_b64}\n", "", expected)[0] == "GUEST_POLICY_MISMATCH"

    # HIGH-02: Strict DNS process exit handling
    refused_pkt = _build_dns_response_bytes(rcode=5)
    refused_line = _encode_dns_response_marker(refused_pkt)
    assert diagnostics.classify_dns_rcode_probe(0, refused_line, "")[0] == "DNS_REFUSED"
    assert diagnostics.classify_dns_rcode_probe(1, refused_line, "")[0] == "DNS_INCONCLUSIVE"
    assert diagnostics.classify_dns_rcode_probe(1, "DNS_RCODE_PROBE:TIMEOUT 127.0.0.1\n", "")[0] == "DNS_INCONCLUSIVE"

    # MEDIUM-01: DNS TC bit, trailing garbage, truncated RR
    # TC=1 (bit 9 of flags) with RCODE=5 -> DNS_INCONCLUSIVE
    flags_tc = (1 << 15) | (1 << 9) | 5
    hdr_tc = struct.pack("!HHHHHH", 0x1A2B, flags_tc, 1, 0, 0, 0)
    pkt_tc = hdr_tc + b"\x04pypi\x03org\x00" + struct.pack("!HH", 1, 1)
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_tc), "")[0] == "DNS_INCONCLUSIVE"

    # Valid REFUSED response with no trailing bytes -> DNS_REFUSED; with trailing garbage -> DNS_INCONCLUSIVE
    assert diagnostics.classify_dns_rcode_probe(0, refused_line, "")[0] == "DNS_REFUSED"
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(refused_pkt + b"\xde\xad"), "")[0] == "DNS_INCONCLUSIVE"

    # Truncated resource record (ancount=1 but missing RR bytes) -> DNS_INCONCLUSIVE
    hdr_an1 = struct.pack("!HHHHHH", 0x1A2B, (1 << 15) | 5, 1, 1, 0, 0)
    pkt_trunc_rr = hdr_an1 + b"\x04pypi\x03org\x00" + struct.pack("!HH", 1, 1) + b"\xc0\x0c\x00\x01"
    assert diagnostics.classify_dns_rcode_probe(0, _encode_dns_response_marker(pkt_trunc_rr), "")[0] == "DNS_INCONCLUSIVE"

    # MEDIUM-02: Require complete TCP diagnostic summary
    # Missing TOTAL -> INCONCLUSIVE
    no_total = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, no_total, "")[0] == "INCONCLUSIVE"

    # Duplicate TOTAL -> INCONCLUSIVE
    dup_total = no_total + "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\nDIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, dup_total, "")[0] == "INCONCLUSIVE"

    # Wrong targets count -> INCONCLUSIVE
    bad_targets = no_total + "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=2\n"
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, bad_targets, "")[0] == "INCONCLUSIVE"

    # Missing per-target ms -> INCONCLUSIVE
    missing_ms = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, missing_ms, "")[0] == "INCONCLUSIVE"

    # Duplicate per-target ms -> INCONCLUSIVE
    dup_ms = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00 ms=2.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, dup_ms, "")[0] == "INCONCLUSIVE"

    # Valid complete summary -> BLOCKED_CONNECT
    complete_ok = no_total + "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, complete_ok, "")[0] == "BLOCKED_CONNECT"

    # Any CONNECTED marker still takes precedence -> CONNECTED (even mixed)
    mixed_conn = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECTED 8.8.8.8 443 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=2.00 targets=3\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, mixed_conn, "")[0] == "CONNECTED"


@pytest.mark.asyncio
async def test_d5_5_7_report_integrity_tcp_markers_guest_labels_and_stat_errors(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    import builtins
    import errno
    import os

    expected = list(DENY_ALL_EGRESS_RULES)

    # 1. Markers near the end of long TCP probe output (> 500 chars) are preserved and bounded
    long_err_padding = "A" * 200
    long_conn_refused = (
        f"DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 111 ms=0.17 ConnectionRefusedError('{long_err_padding}')\n"
        f"DIRECT_TCP_PROBE:CONN_REFUSED 8.8.8.8 443 111 ms=0.04 ConnectionRefusedError('{long_err_padding}')\n"
        f"DIRECT_TCP_PROBE:CONN_REFUSED 9.9.9.9 443 111 ms=0.03 ConnectionRefusedError('{long_err_padding}')\n"
        "DIRECT_TCP_PROBE:TOTAL ms=0.45 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0\n"
    )
    status_cr, detail_cr = run_d5_4_live_smoke.classify_direct_tcp_probe(1, long_conn_refused, "")
    assert status_cr == "INCONCLUSIVE"
    assert "DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443" in detail_cr
    assert "DIRECT_TCP_PROBE:TOTAL ms=0.45 targets=3" in detail_cr
    assert "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0" in detail_cr
    assert len(detail_cr) <= 1600

    long_blocked = (
        f"DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=0.20 OSError('{long_err_padding}')\n"
        f"DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=0.20 OSError('{long_err_padding}')\n"
        f"DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=0.20 OSError('{long_err_padding}')\n"
        "DIRECT_TCP_PROBE:TOTAL ms=0.70 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0\n"
    )
    status_blk, detail_blk = run_d5_4_live_smoke.classify_direct_tcp_probe(1, long_blocked, "")
    assert status_blk == "BLOCKED_CONNECT"
    assert "DIRECT_TCP_PROBE:CONNECT_BLOCKED" in detail_blk
    assert "DIRECT_TCP_PROBE:TOTAL ms=0.70 targets=3" in detail_blk
    assert "DIRECT_TCP_META:SUMMARY" in detail_blk

    long_connected = (
        f"DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 111 ms=0.10 ConnectionRefusedError('{long_err_padding}')\n"
        f"DIRECT_TCP_PROBE:CONN_REFUSED 8.8.8.8 443 111 ms=0.10 ConnectionRefusedError('{long_err_padding}')\n"
        "DIRECT_TCP_PROBE:CONNECTED 9.9.9.9 443 ms=2.10 lport=50000\n"
        "DIRECT_TCP_PROBE:TOTAL ms=2.30 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0\n"
    )
    status_conn, detail_conn = run_d5_4_live_smoke.classify_direct_tcp_probe(1, long_connected, "")
    assert status_conn == "CONNECTED"
    assert "DIRECT_TCP_PROBE:CONNECTED 9.9.9.9 443" in detail_conn
    assert "DIRECT_TCP_PROBE:TOTAL ms=2.30 targets=3" in detail_conn
    assert "DIRECT_TCP_META:SUMMARY" in detail_conn

    # 2. All GUEST_POLICY_* labels stay readable while tokens & secrets are redacted
    bundle, sha = _make_bundle(tmp_path)
    secret_tok = "tok_d557_secret_token_999888777"
    other_secret = "unlisted_long_secret_for_d557_check"

    for gp_output, expected_label in (
        (f"GUEST_POLICY_PROBE:UNAVAILABLE stat:ENOENT\n", "GUEST_POLICY_UNAVAILABLE"),
        (
            "GUEST_POLICY_PROBE:JSON "
            + base64.b64encode(json.dumps({"rules": [dict(r) for r in DENY_ALL_EGRESS_RULES]}).encode()).decode("ascii")
            + "\n",
            "GUEST_POLICY_MATCH",
        ),
        (
            "GUEST_POLICY_PROBE:JSON "
            + base64.b64encode(json.dumps({"rules": [{"domain": "*", "action": "allow"}]}).encode()).decode("ascii")
            + "\n",
            "GUEST_POLICY_MISMATCH",
        ),
        ("GUEST_POLICY_PROBE:MALFORMED oversized\n", "GUEST_POLICY_MALFORMED"),
    ):
        c_rep = MockSpritesClient()
        c_rep.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
        c_rep.command_outputs["pip install"] = (0, "ok", "")
        c_rep.command_outputs["ruff --version"] = (
            0,
            f"ruff 0.17.6\nAuthorization: Bearer {secret_tok}\nsecret={other_secret}\n",
            "",
        )
        c_rep.command_outputs["GUEST_POLICY_PROBE:JSON"] = (0, gp_output, "")
        c_rep.command_outputs["DNS_RCODE_PROBE:RESPONSE"] = (
            0,
            _encode_dns_response_marker(_build_dns_response_bytes(rcode=5), ns_ip="10.0.0.2", src_ip="10.0.0.2"),
            "",
        )
        c_rep.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
        c_rep.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (1, long_conn_refused, "")
        rep = tmp_path / f"rep_{expected_label}.md"
        rc = await run_d5_4_live_smoke.run_d5_4_smoke(
            token=secret_tok, bundle=bundle, adapter=c_rep, sprite_name="repomind-worker-smoke-d55701", report_path=rep
        )
        text = rep.read_text(encoding="utf-8")
        assert rc == 1
        assert f"`{expected_label}`" in text
        assert "DIRECT_TCP_PROBE:TOTAL ms=0.45 targets=3" in text
        assert "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0" in text
        assert secret_tok not in text
        assert other_secret not in text
        assert "[REDACTED]" in text
        assert "[REDACTED_SECRET]" in text
        assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in text

    # 3. Guest-policy filesystem diagnostics via os.stat(): ENOENT, EACCES, EPERM, unexpected OSError, readable
    orig_stat = os.stat
    orig_open = builtins.open

    def _run_gp() -> tuple[str, str]:
        exec(compile(diagnostics.build_guest_policy_probe_script(), "<gp_stat>", "exec"), {})
        out = capsys.readouterr().out
        return diagnostics.classify_guest_policy_probe(0, out, "", expected)

    for err_to_raise, expected_marker in (
        (FileNotFoundError(errno.ENOENT, "missing"), "stat:ENOENT"),
        (PermissionError(errno.EACCES, "denied"), "stat:EACCES"),
        (OSError(errno.EPERM, "not permitted"), "stat:EPERM"),
        (OSError(errno.EIO, "io error"), "stat:OS_ERROR"),
    ):
        def _fail_stat(p, exc=err_to_raise):
            if str(p) == "/.sprite/policy/network.json":
                raise exc
            return orig_stat(p)

        monkeypatch.setattr(os, "stat", _fail_stat)
        st, det = _run_gp()
        assert st == "GUEST_POLICY_UNAVAILABLE"
        assert expected_marker in det

    # Stat succeeds but open() hits EACCES -> UNAVAILABLE open:EACCES (no contents leaked)
    monkeypatch.setattr(os, "stat", lambda p: os.stat_result((0, 0, 0, 0, 0, 0, 10, 0, 0, 0)) if str(p) == "/.sprite/policy/network.json" else orig_stat(p))

    def _fail_open(p, *args, **kwargs):
        if str(p) == "/.sprite/policy/network.json":
            raise PermissionError(errno.EACCES, "open denied")
        return orig_open(p, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _fail_open)
    st_open, det_open = _run_gp()
    assert st_open == "GUEST_POLICY_UNAVAILABLE"
    assert "open:EACCES" in det_open

    # Stat and open() succeed with valid deny-all policy -> GUEST_POLICY_MATCH
    valid_bytes = json.dumps({"rules": [dict(r) for r in DENY_ALL_EGRESS_RULES]}).encode("utf-8")

    def _ok_open(p, *args, **kwargs):
        if str(p) == "/.sprite/policy/network.json":
            return io.BytesIO(valid_bytes)
        return orig_open(p, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _ok_open)
    st_ok, _ = _run_gp()
    assert st_ok == "GUEST_POLICY_MATCH"


@pytest.mark.asyncio
async def test_d5_5_7_1_report_utf8_byte_limit_multibyte_and_line_preservation(tmp_path: Path) -> None:
    # 1. Direct tests across unaligned UTF-8 multibyte boundaries (3-byte CJK & 4-byte emoji)
    for boundary in (80, 81, 82, 83, 120):
        single_line = "🚀" * 100 + "中" * 50
        res = run_d5_4_live_smoke._truncate_report_utf8_bytes(single_line, max_bytes=boundary)
        res_bytes = res.encode("utf-8")
        assert len(res_bytes) <= boundary
        assert res_bytes.decode("utf-8", errors="strict") == res
        assert "[REPORT TRUNCATED TO 65536 UTF-8 BYTES]" in res
        assert res.endswith("\n")

    # Small report within limit stays untouched
    small = "# Short\nВсе хорошо 🚀\n"
    assert run_d5_4_live_smoke._truncate_report_utf8_bytes(small, max_bytes=65_536) == small

    # 2. Multi-line Unicode report < 65,536 chars but > 65,536 UTF-8 bytes via run_d5_4_smoke()
    bundle, sha = _make_bundle(tmp_path)
    secret_tok = "tok_unicode_secret_9876543210"
    # 25,000 lines/chars? Wait: use 20,000 4-byte emoji characters across 200 lines -> ~20,200 chars, ~80,000+ UTF-8 bytes!
    chunk_line = ("🚀" * 100) + f" Bearer {secret_tok}"
    huge_unicode_tools = "ruff 0.17.6\n" + "\n".join([chunk_line] * 210)
    assert len(huge_unicode_tools) < 65_536
    assert len(huge_unicode_tools.encode("utf-8")) > 65_536

    client = MockSpritesClient()
    client.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    client.command_outputs["pip install"] = (0, "ok", "")
    client.command_outputs["ruff --version"] = (0, huge_unicode_tools, "")
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    client.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
        "DIRECT_TCP_META:SUMMARY resolv=ns_count=1(private) route=default_dev=eth0\n",
        "",
    )

    rep = tmp_path / "unicode_report.md"
    rc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok, bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-uni001", report_path=rep
    )
    raw_bytes = rep.read_bytes()
    decoded = raw_bytes.decode("utf-8", errors="strict")

    assert rc == 0
    assert len(raw_bytes) <= 65_536
    assert secret_tok not in decoded
    assert "Bearer" not in decoded or "Bearer [REDACTED]" in decoded
    assert decoded.endswith("[REPORT TRUNCATED TO 65536 UTF-8 BYTES]\n")
    # Complete lines before cutoff stay intact (including verification summary header & complete emoji lines)
    assert "**Final Verdict:** **`PASS`**" in decoded
    assert "🚀" * 100 in decoded
    # No partial line containing half of chunk_line should be emitted before truncation notice
    body_before_notice = decoded.removesuffix(run_d5_4_live_smoke._REPORT_TRUNCATION_NOTICE)
    assert body_before_notice.splitlines()[-1].endswith("Bearer [REDACTED]")



