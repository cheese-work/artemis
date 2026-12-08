"""Host-only unit tests for lease-bound Perfetto startup trace synchronization (CHE-11780).

Uses injected EndpointTransport / DeviceExecutionLock / Popen test doubles only.
Every physical phone capture and measurement remains NOT-RUN here.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click import unstyle
from typer.testing import CliRunner

from artemis.interfaces.cli.assertion_exit import EXIT_INCONCLUSIVE, EXIT_PASS
from artemis.interfaces.cli.main import app
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbEndpoint
from artemis.runtime.device_lock import DeviceBusyError
from artemis.runtime.perfetto_startup_trace import (
    OPERATION,
    SCHEMA_VERSION,
    PerfettoStartupAuthorizationError,
    PerfettoStartupConfigError,
    PerfettoStartupExecutionError,
    capture_startup_trace,
    verify_perfetto_startup_trace_report,
)

SERIAL = "52005dc458d6550f"
PACKAGE = "com.dating.swipe.random.match.livestream"
COMPONENT = "com.dating.swipe.random.match.livestream/com.example.orange_ui.MainActivity"


def _ok_am_stdout(total_ms: int = 1850, *, launch_state: str = "COLD") -> str:
    return (
        f"Stopping: {PACKAGE}\n"
        f"Starting: Intent {{ cmp={COMPONENT} }}\n"
        "Status: ok\n"
        f"LaunchState: {launch_state}\n"
        f"Activity: {COMPONENT}\n"
        f"TotalTime: {total_ms}\n"
        f"WaitTime: {total_ms + 20}\n"
        "Complete\n"
    )


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["adb"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class _FakePipeWriter(io.BytesIO):
    """Captures config bytes written to stdin and records close()."""

    def __init__(self) -> None:
        super().__init__()
        self.written_bytes: bytes = b""
        self.closed_explicitly = False

    def close(self) -> None:
        self.written_bytes = self.getvalue()
        self.closed_explicitly = True
        super().close()


class _FakePerfettoPopen:
    """In-memory Popen double for ``adb -s <serial> shell perfetto ...``."""

    def __init__(
        self,
        *,
        stderr_lines: list[bytes] | None = None,
        stdout_bytes: bytes = b"",
        exit_after_polls: int = 6,
        returncode: int = 0,
        exit_immediately: bool = False,
        never_ready: bool = False,
        never_exit: bool = False,
        on_exit_poll: Callable[[], None] | None = None,
    ) -> None:
        self.stdin = _FakePipeWriter()
        self.stdout = io.BytesIO(stdout_bytes)
        if never_ready:
            self._stderr_lines: list[bytes] = []
        elif stderr_lines is None:
            self._stderr_lines = [
                b"Connected to the Perfetto traced service, TTL: 15s\n",
                b"Configured tracing session 42, #sources:3, duration:15000 ms\n",
            ]
        else:
            self._stderr_lines = list(stderr_lines)
        self.stderr = io.BytesIO(b"".join(self._stderr_lines))
        self._exit_after_polls = exit_after_polls
        self._target_rc = returncode
        self._exit_immediately = exit_immediately
        self._never_exit = never_exit
        self._on_exit_poll = on_exit_poll
        self._poll_count = 0
        self.returncode: int | None = returncode if exit_immediately else None
        self.terminated = False
        self.killed = False
        self.pid = 42424

    def poll(self) -> int | None:
        if self.terminated or self.killed or self._exit_immediately:
            if self.returncode is None:
                self.returncode = -15 if self.terminated else -9
            return self.returncode
        if self._never_exit:
            return None
        self._poll_count += 1
        if self._poll_count >= self._exit_after_polls:
            self.returncode = self._target_rc
            if self._on_exit_poll is not None:
                self._on_exit_poll()
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if self._never_exit and not (self.terminated or self.killed):
            raise subprocess.TimeoutExpired(cmd=["adb"], timeout=timeout or 0.01)
        if self.terminated:
            self.returncode = -15
            return self.returncode
        if self.killed:
            self.returncode = -9
            return self.returncode
        self.returncode = self._target_rc
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class _FakeTransport:
    """In-memory EndpointTransport double that enforces device_policy.authorize."""

    def __init__(
        self,
        *,
        popen_proc: _FakePerfettoPopen | None = None,
        traced_state: str = "running",
        probes_state: str = "running",
        perfetto_version_rc: int = 0,
        am_start_result: subprocess.CompletedProcess | Exception | None = None,
        pidof_stdout: str = "12345\n",
        pull_bytes: bytes = b"\x0a\x10FAKE_PFTRACE_PAYLOAD_BYTES",
        pull_rc: int = 0,
        cleanup_still_exists: bool = False,
        rm_rc: int = 0,
        is_revoked: Callable[[], bool] | None = None,
        on_operation: Callable[[str, list[str]], None] | None = None,
    ) -> None:
        self.endpoint = AdbEndpoint.local()
        self.popen_proc = popen_proc or _FakePerfettoPopen()
        self.traced_state = traced_state
        self.probes_state = probes_state
        self.perfetto_version_rc = perfetto_version_rc
        self.am_start_result = (
            am_start_result if am_start_result is not None else _completed(_ok_am_stdout())
        )
        self.pidof_stdout = pidof_stdout
        self.pull_bytes = pull_bytes
        self.pull_rc = pull_rc
        self.cleanup_still_exists = cleanup_still_exists
        self.rm_rc = rm_rc
        self._is_revoked = is_revoked
        self._on_operation = on_operation
        self.run_calls: list[list[str]] = []
        self.popen_calls: list[list[str]] = []
        self.post_revocation_calls: list[list[str]] = []

    def _record_call(self, op_name: str, argv: list[str]) -> None:
        if self._is_revoked is not None and self._is_revoked():
            self.post_revocation_calls.append(argv)
        if self._on_operation is not None:
            self._on_operation(op_name, argv)

    def run(self, arguments, **kwargs) -> subprocess.CompletedProcess:
        argv = list(arguments)
        device_policy.authorize(argv)
        self.run_calls.append(argv)

        if argv[2:] == ["shell", "getprop", "init.svc.traced"]:
            self._record_call("preflight_traced", argv)
            return _completed(f"{self.traced_state}\n")
        if argv[2:] == ["shell", "getprop", "init.svc.traced_probes"]:
            self._record_call("preflight_probes", argv)
            return _completed(f"{self.probes_state}\n")
        if argv[2:] == ["shell", "perfetto", "--version"]:
            self._record_call("preflight_version", argv)
            return _completed(
                "Perfetto v42.0\n" if self.perfetto_version_rc == 0 else "",
                "" if self.perfetto_version_rc == 0 else "not found",
                self.perfetto_version_rc,
            )
        if argv[2:5] == ["shell", "rm", "-f"]:
            has_pulled = any(len(c) == 5 and c[2] == "pull" for c in self.run_calls[:-1])
            op_name = (
                "export_rm"
                if has_pulled
                else ("cleanup_rm" if self.popen_calls else "capture_preclean")
            )
            self._record_call(op_name, argv)
            return _completed("", "" if self.rm_rc == 0 else "rm failed", self.rm_rc)
        if argv[2:4] == ["shell", "ls"]:
            self._record_call("export_ls", argv)
            if self.cleanup_still_exists:
                return _completed(f"{argv[4]}\n", "", 0)
            return _completed("", "No such file or directory", 1)
        if argv[2:7] == ["shell", "am", "start", "-W", "-S"]:
            self._record_call("launch", argv)
            if isinstance(self.am_start_result, Exception):
                raise self.am_start_result
            return self.am_start_result
        if argv[2:5] == ["shell", "pidof", "-s"]:
            self._record_call("post_launch_pid", argv)
            return _completed(self.pidof_stdout, "", 0 if self.pidof_stdout.strip() else 1)
        if len(argv) == 5 and argv[2] == "pull":
            self._record_call("export_pull", argv)
            if self.pull_rc == 0:
                Path(argv[4]).write_bytes(self.pull_bytes)
                return _completed(f"{argv[3]}: 1 file pulled.\n", "", 0)
            return _completed("", "adb: error: remote object does not exist", self.pull_rc)

        raise AssertionError(f"Unexpected transport.run argv: {argv}")

    def popen(self, arguments, **kwargs) -> Any:
        argv = list(arguments)
        device_policy.authorize(argv)
        self.popen_calls.append(argv)
        self._record_call("capture_popen", argv)
        return self.popen_proc


def _fake_lock(
    *, acquire_error: Exception | None = None, handoff_results: list[bool] | None = None
):
    lock = MagicMock()
    lock.acquire = MagicMock(side_effect=acquire_error)
    lock.release = MagicMock()
    if handoff_results is None:
        lock.validate_handoff = MagicMock(return_value=True)
    else:
        results = list(handoff_results)

        def _next() -> bool:
            return results.pop(0) if results else False

        lock.validate_handoff = MagicMock(side_effect=_next)
    return lock


def _write_config(
    tmp_path: Path, name: str = "startup.pb", content: bytes = b"\x08\x01cfg"
) -> Path:
    cfg = tmp_path / name
    cfg.write_bytes(content)
    return cfg


# ---------------------------------------------------------------------------
# Input / config validation & shell-injection rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("serial", ""),
        ("serial", "abc; rm -rf /"),
        ("package", "notapackage"),
        ("component", f"{PACKAGE}/.MainActivity"),
        ("component", "com.other.pkg/com.other.pkg.MainActivity"),
        ("component", f"{COMPONENT} && id"),
        ("config_format", "yaml"),
        ("ready_timeout_seconds", 0.0),
        ("warmup_seconds", -1.0),
        ("launch_timeout_seconds", 500.0),
        ("stop_timeout_seconds", 0.1),
    ],
)
def test_config_validation_rejects_bad_inputs(tmp_path: Path, field: str, bad_value: Any):
    cfg = _write_config(tmp_path)
    kwargs: dict[str, Any] = {
        "serial": SERIAL,
        "package": PACKAGE,
        "component": COMPONENT,
        "config_path": cfg,
        "output_dir": tmp_path / "out",
        "transport": _FakeTransport(),
        "lock": _fake_lock(),
    }
    kwargs[field] = bad_value
    with pytest.raises(PerfettoStartupConfigError):
        capture_startup_trace(**kwargs)


def test_missing_empty_or_oversized_config_rejected(tmp_path: Path):
    transport = _FakeTransport()
    with pytest.raises(PerfettoStartupConfigError, match="missing"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=tmp_path / "nope.pb",
            output_dir=tmp_path / "out",
            transport=transport,
            lock=_fake_lock(),
        )
    empty = _write_config(tmp_path, "empty.pb", b"")
    with pytest.raises(PerfettoStartupConfigError, match="empty"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=empty,
            output_dir=tmp_path / "out",
            transport=transport,
            lock=_fake_lock(),
        )
    huge = _write_config(tmp_path, "huge.pb", b"x" * (256 * 1024 + 1))
    with pytest.raises(PerfettoStartupConfigError, match="exceeds"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=huge,
            output_dir=tmp_path / "out",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.run_calls == []
    assert transport.popen_calls == []


def test_chat_session_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTEMIS_CHAT_SESSION_ID", "chat-1")
    with pytest.raises(PerfettoStartupConfigError, match="chat"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            transport=_FakeTransport(),
            lock=_fake_lock(),
        )


# ---------------------------------------------------------------------------
# Authorization, lease handoff, and restricted-device policy
# ---------------------------------------------------------------------------


def test_require_lease_handoff_without_env_fails_before_adb_and_clears_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    out = tmp_path / "out"
    out.mkdir()
    stale = out / "perfetto_startup_trace.json"
    stale.write_text('{"stale": true}', encoding="utf-8")

    transport = _FakeTransport()
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupAuthorizationError, match="ARTEMIS_DEVICE_LEASE_HANDOFF"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=out,
            require_lease_handoff=True,
            transport=transport,
            lock=lock,
        )
    assert not stale.exists()
    assert transport.run_calls == []
    assert transport.popen_calls == []
    lock.acquire.assert_not_called()


def test_busy_lock_fails_closed(tmp_path: Path):
    transport = _FakeTransport()
    lock = _fake_lock(acquire_error=DeviceBusyError("held by another run"))
    with pytest.raises(PerfettoStartupAuthorizationError, match="held by another run"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            transport=transport,
            lock=lock,
        )
    assert transport.run_calls == []
    assert transport.popen_calls == []


def test_restricted_device_denied_before_perfetto_without_widening_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ARTEMIS_DEVICE_POLICY", "enabled")
    monkeypatch.setenv("ARTEMIS_RESTRICTED_SERIALS", SERIAL)
    out = tmp_path / "out"
    transport = _FakeTransport()
    lock = _fake_lock()

    with pytest.raises(PerfettoStartupAuthorizationError, match="device_policy_denied"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=out,
            run_id="che11780-restricted",
            transport=transport,
            lock=lock,
        )

    assert transport.run_calls == []
    assert transport.popen_calls == []
    assert (out / "command_receipt.json").is_file()
    lock.release.assert_called_once()


# ---------------------------------------------------------------------------
# Happy path (pb & pbtxt) + manifest verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg_name", "expect_txt_flag"),
    [
        ("startup.pb", False),
        ("startup.pbtxt", True),
    ],
)
def test_happy_path_synchronized_capture_export_cleanup_and_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg_name: str, expect_txt_flag: bool
):
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", "handoff-token-1")
    cfg_bytes = b"duration_ms: 15000\n" if expect_txt_flag else b"\x08\x01\x12\x04test"
    cfg = _write_config(tmp_path, cfg_name, cfg_bytes)
    out = tmp_path / "out"
    proc = _FakePerfettoPopen(exit_after_polls=6)
    transport = _FakeTransport(popen_proc=proc)
    lock = _fake_lock()

    result = capture_startup_trace(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        config_path=cfg,
        output_dir=out,
        run_id="che11395-base-trace-01",
        case_pin="sha256:casehash",
        app_pin="sha256:apphash",
        warmup_seconds=0.0,
        require_lease_handoff=True,
        transport=transport,
        lock=lock,
        poll_interval_seconds=0.001,
    )

    # Exact config bytes streamed to perfetto stdin
    assert proc.stdin.closed_explicitly
    assert proc.stdin.written_bytes == cfg_bytes

    # Exactly one popen call with exact argv
    assert len(transport.popen_calls) == 1
    popen_argv = transport.popen_calls[0]
    assert popen_argv[:4] == ["-s", SERIAL, "shell", "perfetto"]
    if expect_txt_flag:
        assert "--txt" in popen_argv
    else:
        assert "--txt" not in popen_argv
    assert "-c" in popen_argv and "-" in popen_argv and "-o" in popen_argv

    # Exact call sequence: preflight -> pre-clean -> am start -> pidof -> pull -> post-clean rm -> ls verify
    verbs = [c[2:5] for c in transport.run_calls]
    assert verbs[0] == ["shell", "getprop", "init.svc.traced"]
    assert verbs[1] == ["shell", "getprop", "init.svc.traced_probes"]
    assert verbs[2] == ["shell", "perfetto", "--version"]
    assert verbs[3] == ["shell", "rm", "-f"]
    assert verbs[4] == ["shell", "am", "start"]
    assert verbs[5] == ["shell", "pidof", "-s"]
    assert verbs[6][0] == "pull"
    assert verbs[7] == ["shell", "rm", "-f"]
    assert verbs[8][:2] == ["shell", "ls"]

    # Exported files & hashes
    trace_file = out / "startup.pftrace"
    sha_sidecar = out / "startup.pftrace.sha256"
    manifest_file = out / "perfetto_startup_trace.json"
    outcome_file = out / "run_outcome.json"
    assert trace_file.read_bytes() == transport.pull_bytes
    expected_trace_sha = hashlib.sha256(transport.pull_bytes).hexdigest()
    assert (
        sha_sidecar.read_text(encoding="utf-8").strip() == f"{expected_trace_sha}  startup.pftrace"
    )
    assert manifest_file.is_file()
    assert outcome_file.is_file()

    report = result["report"]
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["operation"] == OPERATION
    assert report["config"]["sha256"] == hashlib.sha256(cfg_bytes).hexdigest()
    assert report["launch"]["total_time_ms"] == 1850
    assert report["launch"]["post_launch_pid"] == 12345
    assert report["launch"]["valid"] is True
    assert report["perfetto"]["session_id"] == 42
    assert report["export"]["trace_sha256"] == expected_trace_sha
    assert report["export"]["size_bytes"] == len(transport.pull_bytes)
    assert report["device_cleanup"]["verified_absent"] is True
    assert report["test_summary"]["passed"] > 0
    assert report["test_summary"]["failed"] == 0
    lock.release.assert_called_once()

    # Fail-closed verifier accepts untouched manifest + trace
    verified = verify_perfetto_startup_trace_report(
        manifest_file,
        serial=SERIAL,
        package=PACKAGE,
        run_id="che11395-base-trace-01",
        component=COMPONENT,
        expected_config_sha256=hashlib.sha256(cfg_bytes).hexdigest(),
    )
    assert verified["report_sha256"] == report["report_sha256"]


# ---------------------------------------------------------------------------
# Failure paths: preflight, ready, launch, stop, export, cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"traced_state": "stopped"}, "init.svc.traced"),
        ({"probes_state": "stopped"}, "init.svc.traced_probes"),
        ({"perfetto_version_rc": 127}, "perfetto --version"),
    ],
)
def test_preflight_failures_stop_before_capture(tmp_path: Path, kwargs: dict[str, Any], match: str):
    transport = _FakeTransport(**kwargs)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match=match):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            transport=transport,
            lock=lock,
        )
    assert transport.popen_calls == []
    lock.release.assert_called_once()


def test_perfetto_early_exit_before_ready_never_launches_app(tmp_path: Path):
    proc = _FakePerfettoPopen(
        stderr_lines=[b"Invalid config\n"], exit_immediately=True, returncode=1
    )
    transport = _FakeTransport(popen_proc=proc)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match="perfetto_early_exit"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )
    assert not any(c[2:4] == ["shell", "am"] for c in transport.run_calls)
    assert any(c[2:5] == ["shell", "rm", "-f"] for c in transport.run_calls[4:])
    lock.release.assert_called_once()


def test_perfetto_ready_timeout_terminates_and_cleans_up_without_launch(tmp_path: Path):
    proc = _FakePerfettoPopen(never_ready=True, never_exit=True)
    transport = _FakeTransport(popen_proc=proc)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match="perfetto_ready_timeout"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            ready_timeout_seconds=0.1,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.005,
        )
    assert proc.terminated or proc.killed
    assert not any(c[2:4] == ["shell", "am"] for c in transport.run_calls)
    assert any(c[2:5] == ["shell", "rm", "-f"] for c in transport.run_calls[4:])
    lock.release.assert_called_once()


@pytest.mark.parametrize(
    ("am_result", "match"),
    [
        (_completed(_ok_am_stdout(500, launch_state="WARM")), "non_cold_launch_state"),
        (_completed("Status: ok\nComplete\n"), "missing_total_time"),
        (subprocess.TimeoutExpired(cmd=["adb"], timeout=1.0), "launch_timeout"),
    ],
)
def test_launch_failure_aborts_perfetto_and_cleans_device_trace(
    tmp_path: Path, am_result: Any, match: str
):
    proc = _FakePerfettoPopen(never_exit=True)
    transport = _FakeTransport(popen_proc=proc, am_start_result=am_result)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match=match):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            warmup_seconds=0.0,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )
    assert proc.terminated or proc.killed
    assert any(c[2:5] == ["shell", "rm", "-f"] for c in transport.run_calls[5:])
    assert not (tmp_path / "out" / "perfetto_startup_trace.json").exists()
    lock.release.assert_called_once()


@pytest.mark.parametrize("perfetto_rc", [0, 1])
def test_perfetto_exit_during_launch_fails_closed_even_on_zero_exit(
    tmp_path: Path, perfetto_rc: int
):
    proc = _FakePerfettoPopen(never_exit=True)

    def _on_op(op_name: str, _argv: list[str]) -> None:
        if op_name == "launch":
            proc._never_exit = False
            proc.returncode = perfetto_rc

    transport = _FakeTransport(popen_proc=proc, on_operation=_on_op)
    lock = _fake_lock()
    out = tmp_path / "out"
    with pytest.raises(
        PerfettoStartupExecutionError,
        match=rf"perfetto_early_exit:{perfetto_rc}.*during launch",
    ):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=out,
            warmup_seconds=0.0,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )

    assert not any(c[2:5] == ["shell", "pidof", "-s"] for c in transport.run_calls)
    assert not any(c[2] == "pull" for c in transport.run_calls)
    assert any(c[2:5] == ["shell", "rm", "-f"] for c in transport.run_calls[5:])
    assert not (out / "perfetto_startup_trace.json").exists()
    assert not (out / "startup.pftrace").exists()
    assert not (out / "run_outcome.json").exists()
    lock.release.assert_called_once()


def test_stop_timeout_terminates_cleans_up_and_fails_closed(tmp_path: Path):
    proc = _FakePerfettoPopen(never_exit=True)
    transport = _FakeTransport(popen_proc=proc)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match="perfetto_stop_timeout"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            warmup_seconds=0.0,
            stop_timeout_seconds=0.5,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.01,
        )
    assert proc.terminated or proc.killed
    assert any(c[2:5] == ["shell", "rm", "-f"] for c in transport.run_calls[6:])
    lock.release.assert_called_once()


def test_stop_nonzero_exit_fails_closed(tmp_path: Path):
    proc = _FakePerfettoPopen(exit_after_polls=6, returncode=2)
    transport = _FakeTransport(popen_proc=proc)
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match="perfetto_nonzero_exit:2"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            warmup_seconds=0.0,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )
    assert not any(c[2] == "pull" for c in transport.run_calls)
    lock.release.assert_called_once()


# ---------------------------------------------------------------------------
# Mid-flight lease expiry / revocation (ZERO post-revocation ADB commands!)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("revoke_on_op", "expected_run_calls", "expect_popen"),
    [
        ("before_preflight", 0, False),
        ("preflight_traced", 1, False),
        ("preflight_probes", 2, False),
        ("preflight_version", 3, False),
        ("capture_preclean", 4, False),
        ("capture_popen", 4, True),
        ("warmup", 4, True),
        ("launch", 5, True),
        ("post_launch_pid", 6, True),
        ("stop_wait", 6, True),
        ("export_pull", 7, True),
        ("export_rm", 8, True),
    ],
)
def test_lease_revocation_inside_each_preceding_operation_issues_zero_post_revocation_adb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revoke_on_op: str,
    expected_run_calls: int,
    expect_popen: bool,
):
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", "handoff-token-1")
    revoked = revoke_on_op == "before_preflight"

    proc = _FakePerfettoPopen(
        exit_after_polls=10 if revoke_on_op == "stop_wait" else 5,
        never_exit=(revoke_on_op == "stop_wait"),
    )

    def _on_op(op_name: str, _argv: list[str]) -> None:
        nonlocal revoked
        if op_name == revoke_on_op:
            revoked = True
        elif revoke_on_op == "warmup" and op_name == "capture_popen":
            revoked = True

    transport = _FakeTransport(
        popen_proc=proc,
        is_revoked=lambda: revoked,
        on_operation=_on_op,
    )
    lock = MagicMock()
    lock.acquire = MagicMock()
    lock.release = MagicMock()

    def _validate() -> bool:
        nonlocal revoked
        if revoke_on_op == "stop_wait" and len(transport.run_calls) >= 6:
            revoked = True
        return not revoked

    lock.validate_handoff = MagicMock(side_effect=_validate)

    with pytest.raises(PerfettoStartupAuthorizationError, match="lease handoff"):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            warmup_seconds=0.05 if revoke_on_op == "warmup" else 0.0,
            require_lease_handoff=True,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )

    assert transport.post_revocation_calls == []
    assert len(transport.run_calls) == expected_run_calls
    if expect_popen:
        assert len(transport.popen_calls) == 1
        assert proc.terminated or proc.killed or proc.returncode is not None
    else:
        assert transport.popen_calls == []
    assert not (tmp_path / "out" / "perfetto_startup_trace.json").exists()
    assert not (tmp_path / "out" / "startup.pftrace").exists()
    lock.release.assert_called_once()


@pytest.mark.parametrize(
    "scenario",
    [
        "ready_timeout_with_revocation",
        "launch_failure_with_revocation",
        "launch_timeout_with_revocation",
        "early_exit_during_launch_with_revocation",
        "stop_nonzero_exit_with_revocation",
        "export_pull_failure_with_revocation",
        "export_rm_failure_with_revocation",
        "export_ls_failure_with_revocation",
    ],
)
def test_lease_revocation_during_failing_operation_skips_finally_cleanup_adb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
):
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", "handoff-token-1")
    revoked = False

    never_ready = scenario == "ready_timeout_with_revocation"
    never_exit = scenario in {
        "ready_timeout_with_revocation",
        "launch_failure_with_revocation",
        "launch_timeout_with_revocation",
        "early_exit_during_launch_with_revocation",
    }

    def _revoke_on_exit_poll() -> None:
        nonlocal revoked
        if scenario == "stop_nonzero_exit_with_revocation":
            revoked = True

    proc = _FakePerfettoPopen(
        never_ready=never_ready,
        never_exit=never_exit,
        exit_after_polls=5,
        returncode=2 if scenario == "stop_nonzero_exit_with_revocation" else 0,
        on_exit_poll=_revoke_on_exit_poll,
    )

    am_result: subprocess.CompletedProcess | Exception | None = None
    if scenario == "launch_failure_with_revocation":
        am_result = _completed(_ok_am_stdout(500, launch_state="WARM"))
    elif scenario == "launch_timeout_with_revocation":
        am_result = subprocess.TimeoutExpired(cmd=["adb"], timeout=1.0)

    def _on_op(op_name: str, _argv: list[str]) -> None:
        nonlocal revoked
        if scenario == "ready_timeout_with_revocation" and op_name == "capture_popen":
            revoked = True
        elif (
            scenario
            in {
                "launch_failure_with_revocation",
                "launch_timeout_with_revocation",
                "early_exit_during_launch_with_revocation",
            }
            and op_name == "launch"
        ):
            revoked = True
            if scenario == "early_exit_during_launch_with_revocation":
                proc._never_exit = False
                proc.returncode = 0
        elif scenario == "stop_nonzero_exit_with_revocation" and op_name == "post_launch_pid":
            # Revoke after stop_wait's initial check by flipping on next poll
            pass
        elif scenario == "export_pull_failure_with_revocation" and op_name == "export_pull":
            revoked = True
        elif scenario == "export_rm_failure_with_revocation" and op_name == "export_rm":
            revoked = True
        elif scenario == "export_ls_failure_with_revocation" and op_name == "export_ls":
            revoked = True

    transport = _FakeTransport(
        popen_proc=proc,
        am_start_result=am_result,
        pull_rc=1 if scenario == "export_pull_failure_with_revocation" else 0,
        rm_rc=1 if scenario == "export_rm_failure_with_revocation" else 0,
        cleanup_still_exists=(scenario == "export_ls_failure_with_revocation"),
        is_revoked=lambda: revoked,
        on_operation=_on_op,
    )
    lock = MagicMock()
    lock.acquire = MagicMock()
    lock.release = MagicMock()
    lock.validate_handoff = MagicMock(side_effect=lambda: not revoked)

    with pytest.raises((PerfettoStartupAuthorizationError, PerfettoStartupExecutionError)):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            ready_timeout_seconds=0.1,
            warmup_seconds=0.0,
            require_lease_handoff=True,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )

    assert revoked is True
    assert transport.post_revocation_calls == []
    assert not (tmp_path / "out" / "perfetto_startup_trace.json").exists()
    assert not (tmp_path / "out" / "startup.pftrace").exists()
    lock.release.assert_called_once()


# ---------------------------------------------------------------------------
# Export & device cleanup failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("transport_kwargs", "match"),
    [
        ({"pull_rc": 1}, "trace_pull_failed"),
        ({"pull_bytes": b""}, "trace_empty"),
        ({"cleanup_still_exists": True}, "device_trace_cleanup_failed"),
    ],
)
def test_export_and_cleanup_failures_fail_closed(
    tmp_path: Path, transport_kwargs: dict[str, Any], match: str
):
    transport = _FakeTransport(
        popen_proc=_FakePerfettoPopen(exit_after_polls=6), **transport_kwargs
    )
    lock = _fake_lock()
    with pytest.raises(PerfettoStartupExecutionError, match=match):
        capture_startup_trace(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            config_path=_write_config(tmp_path),
            output_dir=tmp_path / "out",
            warmup_seconds=0.0,
            transport=transport,
            lock=lock,
            poll_interval_seconds=0.001,
        )
    assert not (tmp_path / "out" / "perfetto_startup_trace.json").exists()
    lock.release.assert_called_once()


# ---------------------------------------------------------------------------
# Fail-closed verifier tamper & pin-mismatch checks
# ---------------------------------------------------------------------------


def test_verifier_rejects_tampered_manifest_trace_or_mismatched_pins(tmp_path: Path):
    cfg = _write_config(tmp_path)
    out = tmp_path / "out"
    transport = _FakeTransport(popen_proc=_FakePerfettoPopen(exit_after_polls=6))
    capture_startup_trace(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        config_path=cfg,
        output_dir=out,
        run_id="run-verify-1",
        warmup_seconds=0.0,
        transport=transport,
        lock=_fake_lock(),
        poll_interval_seconds=0.001,
    )
    manifest = out / "perfetto_startup_trace.json"

    with pytest.raises(ValueError, match="serial mismatch"):
        verify_perfetto_startup_trace_report(
            manifest, serial="OTHER", package=PACKAGE, run_id="run-verify-1"
        )
    with pytest.raises(ValueError, match="package mismatch"):
        verify_perfetto_startup_trace_report(
            manifest, serial=SERIAL, package="com.other.app", run_id="run-verify-1"
        )
    with pytest.raises(ValueError, match="run_id mismatch"):
        verify_perfetto_startup_trace_report(
            manifest, serial=SERIAL, package=PACKAGE, run_id="other-run"
        )
    with pytest.raises(ValueError, match="config sha256 mismatch"):
        verify_perfetto_startup_trace_report(
            manifest,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-verify-1",
            expected_config_sha256="0" * 64,
        )

    # Tamper .pftrace bytes on disk
    trace_path = out / "startup.pftrace"
    orig_bytes = trace_path.read_bytes()
    trace_path.write_bytes(orig_bytes + b"tampered")
    with pytest.raises(ValueError, match="trace sha256 mismatch"):
        verify_perfetto_startup_trace_report(
            manifest, serial=SERIAL, package=PACKAGE, run_id="run-verify-1"
        )
    trace_path.write_bytes(orig_bytes)

    # Tamper manifest JSON
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    raw["launch"]["total_time_ms"] = 1
    manifest.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 integrity mismatch"):
        verify_perfetto_startup_trace_report(
            manifest, serial=SERIAL, package=PACKAGE, run_id="run-verify-1"
        )


# ---------------------------------------------------------------------------
# CLI contract (`artemis perfetto-startup`)
# ---------------------------------------------------------------------------


def test_cli_perfetto_startup_outputs_and_exit_codes(tmp_path: Path):
    runner = CliRunner()
    cfg = _write_config(tmp_path)
    out = tmp_path / "cli-out"
    fake_outcome = {
        "manifest_path": str(out / "perfetto_startup_trace.json"),
        "manifest_sha256": "a" * 64,
        "trace_path": str(out / "startup.pftrace"),
        "trace_sha256": "b" * 64,
        "test_summary": {
            "task_status": "completed",
            "passed": 3,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        },
    }
    with patch(
        "artemis.interfaces.cli.commands.perfetto_startup.capture_startup_trace",
        return_value=fake_outcome,
    ):
        res = runner.invoke(
            app,
            [
                "perfetto-startup",
                "--device-serial",
                SERIAL,
                "--locked-app",
                PACKAGE,
                "--component",
                COMPONENT,
                "--config",
                str(cfg),
                "--output-dir",
                str(out),
            ],
        )
    assert res.exit_code == EXIT_PASS
    plain = unstyle(res.output)
    assert f"ARTEMIS_PERFETTO_MANIFEST={fake_outcome['manifest_path']}" in plain
    assert f"ARTEMIS_PERFETTO_MANIFEST_SHA256={fake_outcome['manifest_sha256']}" in plain
    assert f"ARTEMIS_PERFETTO_TRACE={fake_outcome['trace_path']}" in plain
    assert f"ARTEMIS_PERFETTO_TRACE_SHA256={fake_outcome['trace_sha256']}" in plain
    assert "ARTEMIS_ASSERTION_EXIT=0" in plain

    with patch(
        "artemis.interfaces.cli.commands.perfetto_startup.capture_startup_trace",
        side_effect=PerfettoStartupAuthorizationError("lease expired"),
    ):
        res_auth = runner.invoke(
            app,
            [
                "perfetto-startup",
                "--device-serial",
                SERIAL,
                "--locked-app",
                PACKAGE,
                "--component",
                COMPONENT,
                "--config",
                str(cfg),
                "--output-dir",
                str(out),
            ],
        )
    assert res_auth.exit_code == EXIT_INCONCLUSIVE
    assert "ARTEMIS_ASSERTION_EXIT=2" in unstyle(res_auth.output)
