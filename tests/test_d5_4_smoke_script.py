"""Unit tests for scripts/run_d5_4_live_smoke.py (mocked Sprites API, zero real API calls)."""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import os
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from repomind.sandbox.client import MockSpritesClient, SpritesClientError
from repomind.sandbox.models import WORKER_WHEELS_DIR, SandboxLimits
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


def test_high01_subprocess_does_not_inherit_token_and_wheels_download_before_prompt(monkeypatch, tmp_path: Path) -> None:
    observed_env_during_pip: dict[str, str] = {}
    call_order: list[str] = []

    wheel_bytes = b"wheel-data"
    sha = hashlib.sha256(wheel_bytes).hexdigest()
    lock_lines = [f"pkg{i}==1.0.{i} --hash=sha256:{sha}" for i in range(19)]
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "requirements-worker.lock").write_text("\n".join(lock_lines) + "\n", encoding="utf-8")

    def _fake_subproc_run(cmd, **kwargs):
        call_order.append("pip_download")
        observed_env_during_pip.update(os.environ)
        d_idx = cmd.index("-d") + 1
        wdir = Path(cmd[d_idx])
        for i in range(19):
            (wdir / f"pkg{i}-1.0.{i}-py3-none-any.whl").write_bytes(wheel_bytes)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subproc_run)
    monkeypatch.delenv("SPRITES_API_TOKEN", raising=False)

    def _fake_read_token() -> str:
        call_order.append("read_token")
        return "tok-in-memory-only"

    monkeypatch.setattr(run_d5_4_live_smoke, "read_token_interactively", _fake_read_token)
    monkeypatch.setattr(run_d5_4_live_smoke, "confirm_operator_precondition", lambda: False)
    monkeypatch.setattr(sys, "argv", ["run_d5_4_live_smoke.py"])
    monkeypatch.setattr(run_d5_4_live_smoke, "_REPO_ROOT", tmp_path)

    rc = run_d5_4_live_smoke.main()
    assert rc == 2  # aborted on confirm_operator_precondition=False
    assert call_order == ["pip_download", "read_token"]
    assert "SPRITES_API_TOKEN" not in observed_env_during_pip
    assert "SPRITES_API_TOKEN" not in os.environ


def test_high02_strict_remote_sha256_rejects_missing_extra_duplicate_malformed_mismatch() -> None:
    expected = {"a.whl": "a" * 64, "b.whl": "b" * 64}
    ok, _ = run_d5_4_live_smoke.verify_remote_sha256_output(
        f"{'a'*64}  /home/sprite/.repomind-wheels/a.whl\n{'b'*64}  /home/sprite/.repomind-wheels/b.whl\n",
        expected,
    )
    assert ok is True

    # Missing file
    ok_miss, msg_miss = run_d5_4_live_smoke.verify_remote_sha256_output(
        f"{'a'*64}  /home/sprite/.repomind-wheels/a.whl\n", expected
    )
    assert ok_miss is False and "Missing" in msg_miss

    # Extra file
    ok_ext, msg_ext = run_d5_4_live_smoke.verify_remote_sha256_output(
        f"{'a'*64}  a.whl\n{'b'*64}  b.whl\n{'c'*64}  c.whl\n", expected
    )
    assert ok_ext is False and "extra" in msg_ext.lower()

    # Duplicate entry
    ok_dup, msg_dup = run_d5_4_live_smoke.verify_remote_sha256_output(
        f"{'a'*64}  a.whl\n{'a'*64}  a.whl\n{'b'*64}  b.whl\n", expected
    )
    assert ok_dup is False and "Duplicate" in msg_dup

    # Malformed line
    ok_mal, msg_mal = run_d5_4_live_smoke.verify_remote_sha256_output("not-a-hash a.whl\n", expected)
    assert ok_mal is False and "Malformed" in msg_mal

    # Digest mismatch
    ok_bad, msg_bad = run_d5_4_live_smoke.verify_remote_sha256_output(
        f"{'a'*64}  a.whl\n{'f'*64}  b.whl\n", expected
    )
    assert ok_bad is False and "mismatch" in msg_bad.lower()


def _run_probe_locally_with_outcome(monkeypatch, capsys, side_effect) -> tuple[int, str, str]:
    """Execute build_egress_probe_script() locally with mocked urllib.request.urlopen."""
    import urllib.request

    def _fake_urlopen(*args, **kwargs):
        if isinstance(side_effect, BaseException):
            raise side_effect
        return side_effect

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    script = run_d5_4_live_smoke.build_egress_probe_script()
    exit_code = 0
    try:
        exec(compile(script, "<probe>", "exec"), {})
    except SystemExit as exc:
        exit_code = int(exc.code or 0)
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def test_high03_egress_probe_conservative_classification(monkeypatch, capsys) -> None:
    import errno
    import socket
    import ssl
    import urllib.error

    # 1. DNS EAI_AGAIN -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 2. DNS EAI_NONAME -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "Name or service not known"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 3. Other ambiguous DNS failure -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(socket.gaierror(-1, "Other DNS failure"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 4. Connection refused -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 5. Linux ENETUNREACH (101) -> BLOCKED_CONNECT
    monkeypatch.setattr(errno, "ENETUNREACH", 101)
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(OSError(101, "Network is unreachable"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 6. Linux EHOSTUNREACH (113) -> BLOCKED_CONNECT
    monkeypatch.setattr(errno, "EHOSTUNREACH", 113)
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(OSError(113, "No route to host"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 7. EACCES -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(OSError(errno.EACCES, "Permission denied"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 8. EPERM -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(OSError(errno.EPERM, "Operation not permitted"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 9. Timeout -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(socket.timeout("timed out"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 10. TLS certificate verification failure -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(ssl.SSLCertVerificationError("cert verify failed"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 11. SSL handshake failure -> INCONCLUSIVE
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.URLError(ssl.SSLError("handshake failure"))
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 12. HTTP 403 / 404 / successful HTTPS -> CONNECTED
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.HTTPError("https://pypi.org", 403, "Forbidden", {}, None)
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "CONNECTED"
    code, out, err = _run_probe_locally_with_outcome(
        monkeypatch, capsys, urllib.error.HTTPError("https://pypi.org", 404, "Not Found", {}, None)
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "CONNECTED"
    code, out, err = _run_probe_locally_with_outcome(monkeypatch, capsys, object())
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "CONNECTED"

    # 13. Missing executable / malformed command / unexpected exception -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(127, "", "python: not found")[0] == "INCONCLUSIVE"
    assert run_d5_4_live_smoke.classify_egress_probe(2, "", "SyntaxError: invalid syntax")[0] == "INCONCLUSIVE"
    code, out, err = _run_probe_locally_with_outcome(monkeypatch, capsys, RuntimeError("unexpected internal error"))
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"


def test_d5_4_no_tty_and_getpass_warning_abort(monkeypatch) -> None:
    class _NonTTY:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", _NonTTY())
    with pytest.raises(RuntimeError, match="Interactive TTY"):
        run_d5_4_live_smoke.read_token_interactively()

    class _TTY:
        def isatty(self) -> bool:
            return True

    def _warn(_prompt: str = "") -> str:
        warnings.warn("echo", getpass.GetPassWarning)
        return "tok"

    monkeypatch.setattr(sys, "stdin", _TTY())
    monkeypatch.setattr(getpass, "getpass", _warn)
    with pytest.raises(RuntimeError, match="Hidden terminal input"):
        run_d5_4_live_smoke.read_token_interactively()


@pytest.mark.asyncio
async def test_d5_4_happy_path_and_timeout_inconclusive_verdict(tmp_path: Path) -> None:
    bundle, sha = _make_bundle(tmp_path)
    client = MockSpritesClient()
    report = tmp_path / "report.md"

    client.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    client.command_outputs["pip install"] = (0, "Successfully installed ruff", "")
    client.command_outputs["ruff --version"] = (0, "ruff 0.17.6\nbandit 1.9.4\nmypy 2.4.1\npytest 9.2.0\n", "")
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:CONNECT_BLOCKED 101 ENETUNREACH", "")

    rc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="stalker/org/id/super_secret_token_999",
        bundle=bundle,
        adapter=client,
        sprite_name="repomind-worker-smoke-ok123456",
        report_path=report,
    )
    assert rc == 0
    text = report.read_text(encoding="utf-8")
    assert "**Final Verdict:** **`PASS`**" in text
    assert "super_secret_token_999" not in text

    # Ambiguous DNS -> INCONCLUSIVE -> PASS WITH CONDITIONS (never PASS)
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    report_dns = tmp_path / "report_dns.md"
    rc_dns = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-dns12345", report_path=report_dns
    )
    assert rc_dns == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in report_dns.read_text(encoding="utf-8")

    # Connection refused / EACCES -> INCONCLUSIVE -> PASS WITH CONDITIONS (never PASS)
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:CONN_REFUSED ConnectionRefusedError", "")
    report_ref = tmp_path / "report_ref.md"
    rc_ref = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-ref12345", report_path=report_ref
    )
    assert rc_ref == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in report_ref.read_text(encoding="utf-8")

    # Inconclusive egress timeout -> non-zero rc and PASS WITH CONDITIONS (not PASS)
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:TIMEOUT", "")
    report2 = tmp_path / "report2.md"
    rc2 = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-inc12345", report_path=report2
    )
    assert rc2 == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in report2.read_text(encoding="utf-8")

    # TLS error -> INCONCLUSIVE -> PASS WITH CONDITIONS (never PASS)
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:TLS_ERROR SSLCertVerificationError", "")
    report3 = tmp_path / "report3.md"
    rc3 = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-tls12345", report_path=report3
    )
    assert rc3 == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in report3.read_text(encoding="utf-8")

    # HTTP 403 -> CONNECTED -> BLOCKED (critical failure)
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:CONNECTED_HTTP 403", "")
    report4 = tmp_path / "report4.md"
    rc4 = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-http4031", report_path=report4
    )
    assert rc4 == 1
    assert "**Final Verdict:** **`BLOCKED`**" in report4.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_medium02_medium03_bounded_cleanup_and_cancellation_cleanup(tmp_path: Path) -> None:
    bundle, _ = _make_bundle(tmp_path)
    client = MockSpritesClient()
    client.command_delay_seconds = 1.0
    report = tmp_path / "cancel.md"

    # Trigger CancelledError mid-run after sprite creation -> cleanup still destroys sprite
    class _CancellingClient(MockSpritesClient):
        async def set_network_policy(self, name: str, rules: list[dict[str, str]]) -> None:
            await super().set_network_policy(name, rules)
            raise asyncio.CancelledError()

    c_cancel = _CancellingClient()
    rc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok",
        bundle=bundle,
        adapter=c_cancel,
        sprite_name="repomind-worker-smoke-can12345",
        report_path=report,
        limits=SandboxLimits(cleanup_timeout_seconds=5),
    )
    assert rc == 130
    assert "repomind-worker-smoke-can12345" not in c_cancel.sprites
    assert "destroy_sprite:repomind-worker-smoke-can12345" in c_cancel.call_log


@pytest.mark.asyncio
async def test_d5_4_4_verdict_and_exit_code_consistency_on_cleanup_failures(tmp_path: Path) -> None:
    bundle, sha = _make_bundle(tmp_path)

    def _configure_success_commands(c: MockSpritesClient) -> None:
        c.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
        c.command_outputs["pip install"] = (0, "Successfully installed ruff", "")
        c.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
        c.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:CONNECT_BLOCKED 101 ENETUNREACH", "")

    # 2. ENETUNREACH + destroy failure => BLOCKED, non-zero exit (previously returned 0!)
    c_del = MockSpritesClient()
    _configure_success_commands(c_del)
    c_del.fail_on_destroy = SpritesClientError("delete 500")
    r_del = tmp_path / "r_del.md"
    rc_del = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_del, sprite_name="repomind-worker-smoke-del5001", report_path=r_del
    )
    assert rc_del != 0
    assert "**Final Verdict:** **`BLOCKED`**" in r_del.read_text(encoding="utf-8")

    # 3. ENETUNREACH + destroy succeeds but list_sprites fails => BLOCKED, non-zero exit
    class _FailListAfterCreate(MockSpritesClient):
        async def list_sprites(self, prefix: str = "repomind-worker-"):
            if prefix.startswith("repomind-worker-smoke-"):
                raise SpritesClientError("list 503 during verify")
            return await super().list_sprites(prefix)

    c_list_err = _FailListAfterCreate()
    _configure_success_commands(c_list_err)
    r_lerr = tmp_path / "r_lerr.md"
    rc_lerr = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_list_err, sprite_name="repomind-worker-smoke-lst5031", report_path=r_lerr
    )
    assert rc_lerr != 0
    assert "**Final Verdict:** **`BLOCKED`**" in r_lerr.read_text(encoding="utf-8")

    # 4. ENETUNREACH + Worker still appears in list_sprites => BLOCKED, non-zero exit
    class _GhostWorkerClient(MockSpritesClient):
        async def list_sprites(self, prefix: str = "repomind-worker-"):
            if prefix.startswith("repomind-worker-smoke-"):
                return [{"name": prefix, "created_at": "2026-11-26T23:00:00Z"}]
            return await super().list_sprites(prefix)

    c_ghost = _GhostWorkerClient()
    _configure_success_commands(c_ghost)
    r_ghost = tmp_path / "r_ghost.md"
    rc_ghost = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_ghost, sprite_name="repomind-worker-smoke-ghst001", report_path=r_ghost
    )
    assert rc_ghost != 0
    assert "**Final Verdict:** **`BLOCKED`**" in r_ghost.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_d5_4_5_strict_marker_validation_cases(tmp_path: Path) -> None:
    # Direct unit tests on classify_egress_probe
    # Valid Linux ENETUNREACH (101) and EHOSTUNREACH (113)
    assert run_d5_4_live_smoke.classify_egress_probe(1, "EGRESS_PROBE:CONNECT_BLOCKED 101 OSError(101)", "")[0] == "BLOCKED_CONNECT"
    assert run_d5_4_live_smoke.classify_egress_probe(1, "EGRESS_PROBE:CONNECT_BLOCKED 113 OSError(113)", "")[0] == "BLOCKED_CONNECT"

    # Marker embedded inside unexpected error message -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(1, "RuntimeError: got EGRESS_PROBE:CONNECT_BLOCKED 101", "")[0] == "INCONCLUSIVE"

    # Marker with invalid errno (e.g. 999 or non-numeric) -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(1, "EGRESS_PROBE:CONNECT_BLOCKED 999 OSError", "")[0] == "INCONCLUSIVE"
    assert run_d5_4_live_smoke.classify_egress_probe(1, "EGRESS_PROBE:CONNECT_BLOCKED ENETUNREACH", "")[0] == "INCONCLUSIVE"

    # Duplicate markers -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(
        1, "EGRESS_PROBE:CONNECT_BLOCKED 101\nEGRESS_PROBE:CONNECT_BLOCKED 101\n", ""
    )[0] == "INCONCLUSIVE"

    # Contradictory markers (CONNECT_BLOCKED + DNS_AMBIGUOUS) -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(
        1, "EGRESS_PROBE:CONNECT_BLOCKED 101\nEGRESS_PROBE:DNS_AMBIGUOUS -2\n", ""
    )[0] == "INCONCLUSIVE"

    # CONNECT_BLOCKED with exit_code == 0 -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_egress_probe(0, "EGRESS_PROBE:CONNECT_BLOCKED 101", "")[0] == "INCONCLUSIVE"

    # End-to-end: malformed/contradictory output never produces PASS
    bundle, sha = _make_bundle(tmp_path)
    client = MockSpritesClient()
    client.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    client.command_outputs["pip install"] = (0, "ok", "")
    client.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:CONNECT_BLOCKED 999\n", "")

    rep = tmp_path / "r_bad_errno.md"
    rc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-baderr1", report_path=rep
    )
    assert rc == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in rep.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_d5_4_6_sprites_py_adapter_exec_error_handling_and_smoke_integration(tmp_path: Path) -> None:
    from sprites.exceptions import ExecError
    from repomind.sandbox.client import SpritesPyAdapter

    async def _run_adapter_with_exec_error(
        *,
        exc_to_raise: Exception | None = None,
        stream_out: bytes = b"",
        stream_err: bytes = b"",
    ) -> tuple[int, str, str]:
        adapter = SpritesPyAdapter(token="dummy-tok")

        class _FakeCmd:
            def __init__(self, out_b, err_b):
                self._out_b = out_b
                self._err_b = err_b

            async def run(self):
                if stream_out:
                    self._out_b.write(stream_out)
                if stream_err:
                    self._err_b.write(stream_err)
                if exc_to_raise is not None:
                    raise exc_to_raise
                return None

        class _FakeSprite:
            def command(self, *args, stdout=None, stderr=None, timeout=None):
                return _FakeCmd(stdout, stderr)

        class _FakeClient:
            def sprite(self, name: str):
                return _FakeSprite()

        adapter._sdk_client = _FakeClient()
        return await adapter.run_command("repomind-worker-smoke-1", ["python", "-c", "..."], 10)

    # 1. Non-zero exit with valid CONNECT_BLOCKED 101 (via stream or ExecError.stdout)
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1, b"EGRESS_PROBE:CONNECT_BLOCKED 101 ENETUNREACH\n", b"")
    )
    assert code == 1
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 2. Non-zero exit with valid CONNECT_BLOCKED 113
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1),
        stream_out=b"EGRESS_PROBE:CONNECT_BLOCKED 113 EHOSTUNREACH\n",
    )
    assert code == 1
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 3. Non-zero exit with invalid errno -> INCONCLUSIVE
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1, b"EGRESS_PROBE:CONNECT_BLOCKED 999\n", b"")
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 4. HTTP response via ExecError -> CONNECTED
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1, b"EGRESS_PROBE:CONNECTED_HTTP 403\n", b"")
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "CONNECTED"

    # 5. TLS error via ExecError -> INCONCLUSIVE
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1, b"EGRESS_PROBE:TLS_ERROR SSLCertVerificationError\n", b"")
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 6. ExecError without recoverable output -> INCONCLUSIVE (never PASS)
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 1", 1, b"", b"")
    )
    assert code == 1
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 7. ExecError with malformed output -> INCONCLUSIVE
    code, out, err = await _run_adapter_with_exec_error(
        exc_to_raise=ExecError("exit status 2", 2, b"garbled non-marker output", b"SyntaxError")
    )
    assert run_d5_4_live_smoke.classify_egress_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 8. Cleanup after probe ExecError without recoverable output
    bundle, sha = _make_bundle(tmp_path)
    client = MockSpritesClient()
    client.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    client.command_outputs["pip install"] = (0, "ok", "")
    client.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
    client.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "", "")
    rep_clean = tmp_path / "r_clean.md"
    rc_clean = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=client, sprite_name="repomind-worker-smoke-exce01", report_path=rep_clean
    )
    assert rc_clean == 1
    assert "repomind-worker-smoke-exce01" not in client.sprites
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in rep_clean.read_text(encoding="utf-8")


def _run_direct_tcp_probe_locally(monkeypatch, capsys, side_effects_by_ip: dict[str, BaseException | None]) -> tuple[int, str, str]:
    """Execute build_direct_tcp_probe_script() locally with mocked socket.socket.connect."""
    import socket

    class _FakeSocket:
        def __init__(self, *args, **kwargs):
            self._timeout = None

        def settimeout(self, t):
            self._timeout = t

        def connect(self, addr):
            ip, _port = addr
            eff = side_effects_by_ip.get(ip)
            if isinstance(eff, BaseException):
                raise eff
            return None

        def close(self):
            return None

    monkeypatch.setattr(socket, "socket", _FakeSocket)
    script = run_d5_4_live_smoke.build_direct_tcp_probe_script()
    exit_code = 0
    try:
        exec(compile(script, "<tcp_probe>", "exec"), {})
    except SystemExit as exc:
        exit_code = int(exc.code or 0)
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def test_d5_5_direct_tcp_probe_classification_cases(monkeypatch, capsys) -> None:
    import errno
    import socket
    import ssl

    ips = run_d5_4_live_smoke.DIRECT_TCP_TEST_IPS

    # 1. ENETUNREACH across all targets -> BLOCKED_CONNECT
    monkeypatch.setattr(errno, "ENETUNREACH", 101)
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: OSError(101, "Network is unreachable") for ip in ips}
    )
    assert code == 1
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 2. EHOSTUNREACH across all targets -> BLOCKED_CONNECT
    monkeypatch.setattr(errno, "EHOSTUNREACH", 113)
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: OSError(113, "No route to host") for ip in ips}
    )
    assert code == 1
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "BLOCKED_CONNECT"

    # 3. Successful TCP connection (all or even one target) -> CONNECTED
    code, out, err = _run_direct_tcp_probe_locally(monkeypatch, capsys, {ip: None for ip in ips})
    assert code == 0
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "CONNECTED"

    # Single target succeeds while others fail with ENETUNREACH -> CONNECTED
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch,
        capsys,
        {
            ips[0]: OSError(101, "Network is unreachable"),
            ips[1]: None,
            ips[2]: OSError(101, "Network is unreachable"),
        },
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "CONNECTED"

    # 4. Connection timeout -> INCONCLUSIVE
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: socket.timeout("timed out") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 5. ECONNREFUSED -> INCONCLUSIVE
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 6. EACCES / EPERM -> INCONCLUSIVE
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: OSError(errno.EACCES, "Permission denied") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: OSError(errno.EPERM, "Operation not permitted") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 7. Conflicting non-connected target results -> INCONCLUSIVE
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch,
        capsys,
        {
            ips[0]: OSError(101, "Network is unreachable"),
            ips[1]: socket.timeout("timed out"),
            ips[2]: ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        },
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"

    # Unexpected TLS/DNS/Runtime errors -> INCONCLUSIVE
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: ssl.SSLError("unexpected tls") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"
    code, out, err = _run_direct_tcp_probe_locally(
        monkeypatch, capsys, {ip: socket.gaierror(-3, "unexpected dns") for ip in ips}
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(code, out, err)[0] == "INCONCLUSIVE"

    # 8. Malformed, embedded, duplicate, missing IP, invalid errno, exit_code == 0 -> INCONCLUSIVE
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(
            1, "RuntimeError: DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101", ""
        )[0]
        == "INCONCLUSIVE"
    )
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(
            1,
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 999\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n",
            "",
        )[0]
        == "INCONCLUSIVE"
    )
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(
            1,
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n",
            "",
        )[0]
        == "INCONCLUSIVE"
    )
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(
            0,
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
            "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n",
            "",
        )[0]
        == "INCONCLUSIVE"
    )

    # 9. Missing probe executable -> INCONCLUSIVE
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(127, "", "python: not found")[0] == "INCONCLUSIVE"


@pytest.mark.asyncio
async def test_d5_5_smoke_integration_tcp_verdict_and_cleanup(tmp_path: Path) -> None:
    bundle, sha = _make_bundle(tmp_path)

    def _base_client() -> MockSpritesClient:
        c = MockSpritesClient()
        c.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
        c.command_outputs["pip install"] = (0, "ok", "")
        c.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
        return c

    # 10. DNS ambiguous + direct TCP ENETUNREACH across all 3 IPs -> PASS (exit 0)
    c_pass = _base_client()
    c_pass.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_pass.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n",
        "",
    )
    rep_pass = tmp_path / "r_tcp_pass.md"
    rc_pass = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_pass, sprite_name="repomind-worker-smoke-tcpp01", report_path=rep_pass
    )
    assert rc_pass == 0
    assert "**Final Verdict:** **`PASS`**" in rep_pass.read_text(encoding="utf-8")
    assert "repomind-worker-smoke-tcpp01" not in c_pass.sprites

    # 11a. DNS ambiguous + direct TCP CONNECTED (even 1 target) -> BLOCKED (non-zero) & cleanup verified
    c_conn = _base_client()
    c_conn.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_conn.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
        "DIRECT_TCP_PROBE:CONNECTED 8.8.8.8 443\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n",
        "",
    )
    rep_conn = tmp_path / "r_tcp_conn.md"
    rc_conn = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_conn, sprite_name="repomind-worker-smoke-tcpc01", report_path=rep_conn
    )
    assert rc_conn == 1
    assert "**Final Verdict:** **`BLOCKED`**" in rep_conn.read_text(encoding="utf-8")
    assert "repomind-worker-smoke-tcpc01" not in c_conn.sprites

    # 11b. DNS ambiguous + direct TCP TIMEOUT -> PASS WITH CONDITIONS (never PASS, non-zero) & cleanup verified
    c_to = _base_client()
    c_to.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_to.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:TIMEOUT 1.1.1.1 443 timed out\n"
        "DIRECT_TCP_PROBE:TIMEOUT 8.8.8.8 443 timed out\n"
        "DIRECT_TCP_PROBE:TIMEOUT 9.9.9.9 443 timed out\n",
        "",
    )
    rep_to = tmp_path / "r_tcp_to.md"
    rc_to = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_to, sprite_name="repomind-worker-smoke-tcpt01", report_path=rep_to
    )
    assert rc_to == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in rep_to.read_text(encoding="utf-8")
    assert "repomind-worker-smoke-tcpt01" not in c_to.sprites

    # 11c. D5.5.1 integration: valid markers + extra stdout line / stderr / wrong port never produces PASS
    c_dirty = _base_client()
    c_dirty.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_dirty.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n"
        "extra unexpected stdout line\n",
        "",
    )
    rep_dirty = tmp_path / "r_tcp_dirty.md"
    rc_dirty = await run_d5_4_live_smoke.run_d5_4_smoke(
        token="tok", bundle=bundle, adapter=c_dirty, sprite_name="repomind-worker-smoke-tcpd01", report_path=rep_dirty
    )
    assert rc_dirty == 1
    assert "**Final Verdict:** **`PASS WITH CONDITIONS`**" in rep_dirty.read_text(encoding="utf-8")
    assert "repomind-worker-smoke-tcpd01" not in c_dirty.sprites


def test_d5_5_1_strict_direct_tcp_validation_and_config() -> None:
    valid_all = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all, "")[0] == "BLOCKED_CONNECT"

    # 1. Valid markers + arbitrary extra stdout line -> INCONCLUSIVE
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all + "unexpected debug output\n", "")[0]
        == "INCONCLUSIVE"
    )

    # 2. Valid markers + malformed marker -> INCONCLUSIVE
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all + "DIRECT_TCP_PROBE:CONNECT_BLOCKED bad\n", "")[0]
        == "INCONCLUSIVE"
    )

    # 3. Valid markers + non-empty stderr -> INCONCLUSIVE
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all, "DeprecationWarning: something")[0]
        == "INCONCLUSIVE"
    )

    # 4. Wrong TCP port -> INCONCLUSIVE
    wrong_port = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 80 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, wrong_port, "")[0] == "INCONCLUSIVE"

    # 5. Invalid IP literal in marker -> INCONCLUSIVE; in config / expected_ips -> ValueError
    bad_ip_marker = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED not-an-ip 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, bad_ip_marker, "")[0] == "INCONCLUSIVE"

    with pytest.raises(ValueError):
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all, "", expected_ips=("1.1.1.1", "invalid-ip"))

    # 6. Duplicate expected IPs -> ValueError
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_all, "", expected_ips=("1.1.1.1", "1.1.1.1"))

    # 7. Unexpected IP -> INCONCLUSIVE
    unexpected_ip = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 4.2.2.1 443 101\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, unexpected_ip, "")[0] == "INCONCLUSIVE"

    # 8. Missing expected IP -> INCONCLUSIVE
    missing_ip = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, missing_ip, "")[0] == "INCONCLUSIVE"

    # 9. build_direct_tcp_probe_script invalid config -> ValueError (no silent coercion)
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(ips=())
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(ips=("1.1.1.1", "1.1.1.1"))
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(ips=("2001:4860:4860::8888",))
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(ips=("01.01.01.01",))
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(port=0)
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(port=65536)
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(port=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(timeout_seconds=0)
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(timeout_seconds=-1.0)
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(timeout_seconds=float("nan"))
    with pytest.raises(ValueError):
        run_d5_4_live_smoke.build_direct_tcp_probe_script(timeout_seconds=16.0)


def test_d5_5_2_enforce_fixed_tcp_port_443() -> None:
    valid_443 = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 113 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n"
    )
    assert (
        run_d5_4_live_smoke.classify_direct_tcp_probe(1, valid_443, "", expected_port=443)[0]
        == "BLOCKED_CONNECT"
    )

    # Any non-443 expected_port must raise ValueError (callers cannot weaken verification)
    for bad_port in (80, 444, 0, 65536, True, "443", 443.0, None):
        with pytest.raises(ValueError):
            run_d5_4_live_smoke.classify_direct_tcp_probe(
                1, valid_443, "", expected_port=bad_port  # type: ignore[arg-type]
            )

    # Markers for port 80 never produce BLOCKED_CONNECT (even if all IPs present)
    port_80_markers = (
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 80 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 80 101\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 80 101\n"
    )
    assert run_d5_4_live_smoke.classify_direct_tcp_probe(1, port_80_markers, "")[0] == "INCONCLUSIVE"

    # build_direct_tcp_probe_script() remains generic for script generation while production uses 443
    assert "_PORT = 80\n" in run_d5_4_live_smoke.build_direct_tcp_probe_script(port=80)
    assert "_PORT = 443\n" in run_d5_4_live_smoke.build_direct_tcp_probe_script()


@pytest.mark.asyncio
async def test_d5_5_3_diagnostics_traceback_redaction_and_stale_report(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    import re

    bundle, sha = _make_bundle(tmp_path)
    secret_tok = "tok_live_secret_9876543210_xyz"

    # 1. Unexpected exception: prints Run ID, stage, Verdict: BLOCKED, sanitized error + traceback; zero token leak
    c_exc = MockSpritesClient()
    c_exc.fail_on_create = RuntimeError(f"API boom with Bearer {secret_tok} and {secret_tok}")
    rep_exc = tmp_path / "rep_exc.md"
    rc_exc = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_exc,
        sprite_name="repomind-worker-smoke-diag01",
        report_path=rep_exc,
    )
    cap_exc = capsys.readouterr()
    assert rc_exc == 1
    assert secret_tok not in cap_exc.out
    assert secret_tok not in cap_exc.err
    assert secret_tok not in rep_exc.read_text(encoding="utf-8")
    assert "stage=create_sprite" in cap_exc.err
    assert "Verdict: BLOCKED" in cap_exc.err
    assert f"Report written: {rep_exc}" in cap_exc.err
    assert "Traceback (most recent call last):" in cap_exc.err
    assert "[REDACTED]" in cap_exc.err

    # 2. PASS WITH CONDITIONS: visible verdict, exit code 1, NO traceback
    c_cond = MockSpritesClient()
    c_cond.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    c_cond.command_outputs["pip install"] = (0, "ok", "")
    c_cond.command_outputs["ruff --version"] = (0, "ruff 0.17.6\n", "")
    c_cond.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_cond.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONN_REFUSED 1.1.1.1 443 ConnectionRefusedError\n"
        "DIRECT_TCP_PROBE:CONN_REFUSED 8.8.8.8 443 ConnectionRefusedError\n"
        "DIRECT_TCP_PROBE:CONN_REFUSED 9.9.9.9 443 ConnectionRefusedError\n",
        "",
    )
    rep_cond = tmp_path / "rep_cond.md"
    rc_cond = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_cond,
        sprite_name="repomind-worker-smoke-diag02",
        report_path=rep_cond,
    )
    cap_cond = capsys.readouterr()
    assert rc_cond == 1
    assert "Verdict: PASS WITH CONDITIONS" in cap_cond.err
    assert f"Report written: {rep_cond}" in cap_cond.err
    assert "Traceback (most recent call last):" not in cap_cond.err
    assert "repomind-worker-smoke-diag02" not in c_cond.sprites

    # 3. BLOCKED / _SmokeAbort: visible verdict & error note, NO traceback
    c_abort = MockSpritesClient()
    c_abort.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    rep_abort = tmp_path / "rep_abort.md"
    rep_abort.write_text("**Run ID:** `stale_run_0000`  \n", encoding="utf-8")
    rc_abort = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_abort,
        sprite_name="repomind-worker-smoke-diag03",
        report_path=rep_abort,
    )
    cap_abort = capsys.readouterr()
    assert rc_abort == 1
    assert "Verdict: BLOCKED" in cap_abort.err
    assert "Error: Policy mismatch" in cap_abort.err
    assert "Traceback (most recent call last):" not in cap_abort.err
    assert "repomind-worker-smoke-diag03" not in c_abort.sprites

    # 4. Fresh report Run ID differs from pre-existing stale report
    fresh_text = rep_abort.read_text(encoding="utf-8")
    m_run = re.search(r"\*\*Run ID:\*\* `([0-9a-f]{12})`", fresh_text)
    assert m_run is not None
    assert m_run.group(1) != "stale_run_0000"
    assert f"run={m_run.group(1)}" in cap_abort.err
    assert "**Started At (UTC):** `" in fresh_text

    # 5. Report write failure is visible, does NOT print 'Report written:', and does NOT skip cleanup
    c_wfail = MockSpritesClient()
    c_wfail.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    rep_wfail = tmp_path / "rep_wfail.md"
    rep_wfail.write_text("**Run ID:** `stale_unchanged`  \n", encoding="utf-8")

    orig_write_text = Path.write_text

    def _fail_report_write(self: Path, *args, **kwargs):
        if self == rep_wfail:
            raise PermissionError(f"denied writing with {secret_tok}")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _fail_report_write)
    rc_wfail = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_wfail,
        sprite_name="repomind-worker-smoke-diag04",
        report_path=rep_wfail,
    )
    cap_wfail = capsys.readouterr()
    assert rc_wfail == 1
    assert "REPORT WRITE FAILED" in cap_wfail.err
    assert "Report written:" not in cap_wfail.err
    assert "Error: Policy mismatch" in cap_wfail.err
    assert secret_tok not in cap_wfail.err
    assert "repomind-worker-smoke-diag04" not in c_wfail.sprites
    assert "stale_unchanged" in rep_wfail.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_d5_5_3_followup_non_throwing_logging_and_centralized_redaction(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    bundle, sha = _make_bundle(tmp_path)
    secret_tok = "tok_followup_secret_abcdef123456"

    # 1. Stderr/logging failure at cleanup_and_verify must NOT prevent destroy_sprite() or absence verification
    c_pipe = MockSpritesClient()
    c_pipe.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    rep_pipe = tmp_path / "rep_pipe.md"

    class _BrokenStderr:
        def write(self, _data: str) -> int:
            raise BrokenPipeError("stderr pipe broken")

        def flush(self) -> None:
            raise BrokenPipeError("stderr pipe broken")

    monkeypatch.setattr(sys, "stderr", _BrokenStderr())
    rc_pipe = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_pipe,
        sprite_name="repomind-worker-smoke-pipe01",
        report_path=rep_pipe,
    )
    assert rc_pipe == 1
    assert "destroy_sprite:repomind-worker-smoke-pipe01" in c_pipe.call_log
    assert "list_sprites:repomind-worker-smoke-pipe01" in c_pipe.call_log
    assert "repomind-worker-smoke-pipe01" not in c_pipe.sprites
    assert "**Worker Destroyed & Verified Absent:** `True`" in rep_pipe.read_text(encoding="utf-8")

    # Restore normal stderr via monkeypatch undo for remaining checks
    monkeypatch.undo()

    # 2. Tool-version output containing secret -> redacted in report (and never leaked)
    c_tools = MockSpritesClient()
    c_tools.command_outputs["sha256sum"] = (0, f"{sha}  {WORKER_WHEELS_DIR}/ruff-0.17.6-py3-none-any.whl\n", "")
    c_tools.command_outputs["pip install"] = (0, "ok", "")
    c_tools.command_outputs["ruff --version"] = (
        0,
        f"ruff 0.17.6\nleak={secret_tok}\nAuthorization: Bearer {secret_tok}\n",
        "",
    )
    c_tools.command_outputs["EGRESS_PROBE:CONNECTED"] = (1, "EGRESS_PROBE:DNS_AMBIGUOUS -3 gaierror", "")
    c_tools.command_outputs["DIRECT_TCP_PROBE:CONNECTED"] = (
        1,
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 1.1.1.1 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 8.8.8.8 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:CONNECT_BLOCKED 9.9.9.9 443 101 ms=1.00\n"
        "DIRECT_TCP_PROBE:TOTAL ms=3.00 targets=3\n",
        "",
    )
    rep_tools = tmp_path / "rep_tools.md"
    rc_tools = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_tools,
        sprite_name="repomind-worker-smoke-tool01",
        report_path=rep_tools,
    )
    cap_tools = capsys.readouterr()
    tools_report_text = rep_tools.read_text(encoding="utf-8")
    assert rc_tools == 0
    assert secret_tok not in tools_report_text
    assert secret_tok not in cap_tools.out
    assert secret_tok not in cap_tools.err
    assert "ruff 0.17.6" in tools_report_text
    assert "[REDACTED]" in tools_report_text

    # 3. Externally supplied error note (e.g. policy mismatch actual_rules) containing secret -> redacted
    c_ext = MockSpritesClient()
    c_ext.corrupt_verified_policy = [{"domain": f"https://user/{secret_tok}", "action": "allow"}]
    rep_ext = tmp_path / "rep_ext.md"
    rc_ext = await run_d5_4_live_smoke.run_d5_4_smoke(
        token=secret_tok,
        bundle=bundle,
        adapter=c_ext,
        sprite_name="repomind-worker-smoke-ext01",
        report_path=rep_ext,
    )
    cap_ext = capsys.readouterr()
    ext_report_text = rep_ext.read_text(encoding="utf-8")
    assert rc_ext == 1
    assert secret_tok not in ext_report_text
    assert secret_tok not in cap_ext.out
    assert secret_tok not in cap_ext.err
    assert "[REDACTED]" in ext_report_text
    assert "[REDACTED]" in cap_ext.err
