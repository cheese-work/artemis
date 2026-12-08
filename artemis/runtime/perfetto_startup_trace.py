# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lease-bound host Perfetto startup trace synchronization and export (CHE-11780).

Coordinates exact-serial Perfetto startup capture inside Artemis's existing
:class:`~artemis.runtime.device_lock.DeviceExecutionLock`, broker lease handoff,
:mod:`~artemis.runtime.device_policy`, and
:class:`~artemis.runtime.endpoint_transport.EndpointTransport` lifecycle.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any
import uuid

from artemis._version import __version__
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbTarget
from artemis.runtime.cold_start_timing import (
    ColdStartAuthorizationError,
    ColdStartConfigError,
    _atomic_write_json,
    _canonical_report_sha256,
    _decode_stream,
    _resolve_runner_sha,
    _validate_component,
    _validate_package,
    _validate_serial,
    parse_total_time_ms,
)
from artemis.runtime.device_lock import (
    LEASE_HANDOFF_ENV,
    MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
    DeviceBusyError,
    DeviceExecutionLock,
)
from artemis.runtime.endpoint_transport import EndpointTransport, EndpointUnreachable
from artemis.runtime.run_device_binding import RunDeviceBinding

SCHEMA_VERSION = "artemis.perfetto_startup_trace.v1"
OPERATION = "perfetto_startup_trace"

DEFAULT_READY_TIMEOUT_SECONDS = 10.0
DEFAULT_WARMUP_SECONDS = 0.5
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 30.0
DEFAULT_STOP_TIMEOUT_SECONDS = 45.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.05

_MAX_CONFIG_BYTES = 256 * 1024
_DEVICE_TRACE_DIR = "/data/misc/perfetto-traces"
_HOST_TRACE_FILENAME = "startup.pftrace"
_HOST_SHA_FILENAME = "startup.pftrace.sha256"
_MANIFEST_FILENAME = "perfetto_startup_trace.json"
_OUTCOME_FILENAME = "run_outcome.json"

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_READY_SESSION_RE = re.compile(r"Configured tracing session\s+(\d+)", re.IGNORECASE)
_READY_CONNECTED_RE = re.compile(r"Connected to the Perfetto traced service", re.IGNORECASE)
_PID_RE = re.compile(r"^\s*([0-9]+)\s*$")


class PerfettoStartupConfigError(ColdStartConfigError):
    """Invalid or unsafe Perfetto startup trace invocation parameters."""


class PerfettoStartupAuthorizationError(ColdStartAuthorizationError):
    """Missing, stale, denied, expired, or revoked device/lease/policy authorization."""


class PerfettoStartupExecutionError(RuntimeError):
    """Fail-closed error during Perfetto preflight, readiness, launch, stop, export, or cleanup."""


def _validate_bounded_float(value: float, *, name: str, lo: float, hi: float) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not (lo <= float(value) <= hi)
    ):
        raise PerfettoStartupConfigError(f"{name} must be between {lo} and {hi}.")
    return float(value)


def _resolve_config_format(config_path: Path, config_format: str) -> str:
    fmt = config_format.strip().lower() if isinstance(config_format, str) else ""
    if fmt == "auto":
        return "pbtxt" if config_path.suffix.lower() in {".pbtxt", ".txt"} else "pb"
    if fmt in {"pb", "pbtxt"}:
        return fmt
    raise PerfettoStartupConfigError("config_format must be one of 'auto', 'pb', or 'pbtxt'.")


def _load_config_bytes(config_path: str | Path) -> tuple[Path, bytes, str]:
    path = Path(config_path)
    if not path.is_file():
        raise PerfettoStartupConfigError(f"Perfetto config file missing or unreadable: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PerfettoStartupConfigError(f"Perfetto config file unreadable: {exc}") from exc
    if not raw:
        raise PerfettoStartupConfigError(f"Perfetto config file is empty: {path}")
    if len(raw) > _MAX_CONFIG_BYTES:
        raise PerfettoStartupConfigError(
            f"Perfetto config file exceeds {_MAX_CONFIG_BYTES} bytes limit."
        )
    return path, raw, hashlib.sha256(raw).hexdigest()


def _build_device_trace_path(run_id: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", run_id).strip("_")[:40] or "run"
    suffix = uuid.uuid4().hex[:8]
    return f"{_DEVICE_TRACE_DIR}/artemis_{cleaned}_{suffix}.pftrace"


def _clear_stale_artifacts(out_dir: Path) -> None:
    if not out_dir.is_dir():
        return
    for name in (
        _MANIFEST_FILENAME,
        _OUTCOME_FILENAME,
        _HOST_TRACE_FILENAME,
        _HOST_SHA_FILENAME,
    ):
        (out_dir / name).unlink(missing_ok=True)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _terminate_proc(proc: Any) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass


class _StreamCollector:
    """Drains a subprocess byte stream on a daemon thread and tracks Perfetto readiness."""

    def __init__(self, stream: Any, *, watch_ready: bool = False) -> None:
        self._stream = stream
        self._watch_ready = watch_ready
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self.ready_event = threading.Event()
        self.session_id: int | None = None
        self._thread: threading.Thread | None = None
        if stream is not None:
            self._thread = threading.Thread(target=self._drain, daemon=True)
            self._thread.start()

    def _drain(self) -> None:
        try:
            while True:
                line = self._stream.readline()
                if not line:
                    break
                if isinstance(line, str):
                    line_bytes = line.encode("utf-8", errors="replace")
                    text_line = line
                else:
                    line_bytes = line
                    text_line = line.decode("utf-8", errors="replace")
                with self._lock:
                    self._chunks.append(line_bytes)
                if self._watch_ready:
                    sess = _READY_SESSION_RE.search(text_line)
                    if sess is not None:
                        self.session_id = int(sess.group(1))
                        self.ready_event.set()
                    elif _READY_CONNECTED_RE.search(text_line):
                        self.ready_event.set()
        except (OSError, ValueError):
            return

    def join(self, timeout: float = 1.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def text(self) -> str:
        with self._lock:
            return b"".join(self._chunks).decode("utf-8", errors="replace")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _run_transport(
    transport: Any,
    argv: list[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess:
    try:
        return transport.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (
        device_policy.DevicePolicyDenied,
        device_policy.LeftTestApp,
        EndpointUnreachable,
        OSError,
    ) as exc:
        raise PerfettoStartupAuthorizationError(str(exc)) from exc


def capture_startup_trace(
    *,
    serial: str,
    package: str,
    component: str,
    config_path: str | Path,
    output_dir: str | Path,
    config_format: str = "auto",
    ready_timeout_seconds: float = DEFAULT_READY_TIMEOUT_SECONDS,
    warmup_seconds: float = DEFAULT_WARMUP_SECONDS,
    launch_timeout_seconds: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS,
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    require_lease_handoff: bool = False,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """Run synchronized lease-bound Perfetto startup capture, launch, stop, export, and cleanup."""
    out_dir = Path(output_dir)
    _clear_stale_artifacts(out_dir)

    if os.getenv("ARTEMIS_CHAT_SESSION_ID"):
        raise PerfettoStartupConfigError("perfetto startup trace does not support chat sessions.")

    try:
        clean_serial = _validate_serial(serial)
        clean_package = _validate_package(package)
        clean_component = _validate_component(component, clean_package)
    except ColdStartConfigError as exc:
        raise PerfettoStartupConfigError(str(exc)) from exc

    clean_ready_timeout = _validate_bounded_float(
        ready_timeout_seconds, name="ready_timeout_seconds", lo=0.1, hi=60.0
    )
    clean_warmup = _validate_bounded_float(warmup_seconds, name="warmup_seconds", lo=0.0, hi=10.0)
    clean_launch_timeout = _validate_bounded_float(
        launch_timeout_seconds, name="launch_timeout_seconds", lo=0.1, hi=300.0
    )
    clean_stop_timeout = _validate_bounded_float(
        stop_timeout_seconds, name="stop_timeout_seconds", lo=0.5, hi=300.0
    )
    clean_poll = _validate_bounded_float(
        poll_interval_seconds, name="poll_interval_seconds", lo=0.001, hi=1.0
    )

    cfg_path, cfg_bytes, cfg_sha256 = _load_config_bytes(config_path)
    clean_format = _resolve_config_format(cfg_path, config_format)

    effective_session_id = (
        session_id or os.getenv("ARTEMIS_SESSION_ID") or str(uuid.uuid4())
    ).strip()
    effective_run_id = (run_id or effective_session_id).strip()
    if not effective_session_id or not effective_run_id:
        raise PerfettoStartupConfigError("run_id and session_id must be non-empty.")

    handoff_active = bool(os.getenv(LEASE_HANDOFF_ENV))
    if require_lease_handoff and not handoff_active:
        raise PerfettoStartupAuthorizationError(
            f"{LEASE_HANDOFF_ENV} is required for broker-admitted Perfetto startup capture."
        )

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise PerfettoStartupAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"perfetto startup trace: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None
    proc: Any | None = None
    stdout_collector: _StreamCollector | None = None
    stderr_collector: _StreamCollector | None = None
    device_trace_path = _build_device_trace_path(effective_run_id)
    device_trace_started = False
    device_trace_cleaned = False
    lease_revoked = False
    succeeded = False

    def _require_handoff(stage: str) -> None:
        nonlocal lease_revoked
        if handoff_active and not active_lock.validate_handoff():
            lease_revoked = True
            raise PerfettoStartupAuthorizationError(
                f"Broker execution lease handoff is no longer admitted before {stage}."
            )

    def _guarded_run(
        argv: list[str],
        *,
        stage: str,
        timeout: float,
    ) -> subprocess.CompletedProcess:
        _require_handoff(stage)
        return _run_transport(active_transport, argv, timeout=timeout)

    def _guarded_popen(argv: list[str], *, stage: str) -> Any:
        _require_handoff(stage)
        try:
            return active_transport.popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except (
            device_policy.DevicePolicyDenied,
            device_policy.LeftTestApp,
            EndpointUnreachable,
            OSError,
        ) as exc:
            raise PerfettoStartupAuthorizationError(str(exc)) from exc

    try:
        try:
            acquire_kwargs: dict[str, Any] = {"blocking": False}
            if handoff_active:
                acquire_kwargs["admission_timeout"] = MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS
            active_lock.acquire(**acquire_kwargs)
        except DeviceBusyError as exc:
            raise PerfettoStartupAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise PerfettoStartupAuthorizationError(
                f"Could not evaluate device policy: {exc}"
            ) from exc

        # Stage 1: Preflight daemon & CLI checks
        traced_res = _guarded_run(
            ["-s", clean_serial, "shell", "getprop", "init.svc.traced"],
            stage="preflight_traced",
            timeout=10.0,
        )
        traced_state = _decode_stream(traced_res.stdout).strip()
        if traced_res.returncode != 0 or traced_state != "running":
            raise PerfettoStartupExecutionError(
                f"init.svc.traced is not running (rc={traced_res.returncode}, state={traced_state!r})."
            )

        probes_res = _guarded_run(
            ["-s", clean_serial, "shell", "getprop", "init.svc.traced_probes"],
            stage="preflight_traced_probes",
            timeout=10.0,
        )
        probes_state = _decode_stream(probes_res.stdout).strip()
        if probes_res.returncode != 0 or probes_state != "running":
            raise PerfettoStartupExecutionError(
                "init.svc.traced_probes is not running "
                f"(rc={probes_res.returncode}, state={probes_state!r})."
            )

        ver_res = _guarded_run(
            ["-s", clean_serial, "shell", "perfetto", "--version"],
            stage="preflight_perfetto_version",
            timeout=10.0,
        )
        if ver_res.returncode != 0:
            raise PerfettoStartupExecutionError(
                f"perfetto --version failed (rc={ver_res.returncode})."
            )
        perfetto_version = _decode_stream(ver_res.stdout).strip()

        # Stage 2: Capture start + Ready barrier
        _guarded_run(
            ["-s", clean_serial, "shell", "rm", "-f", device_trace_path],
            stage="capture_preclean",
            timeout=10.0,
        )
        perfetto_argv = ["-s", clean_serial, "shell", "perfetto"]
        if clean_format == "pbtxt":
            perfetto_argv.append("--txt")
        perfetto_argv.extend(["-c", "-", "-o", device_trace_path])

        capture_started_at = _utc_now()
        proc = _guarded_popen(perfetto_argv, stage="capture_start")
        device_trace_started = True

        stdout_collector = _StreamCollector(proc.stdout, watch_ready=False)
        stderr_collector = _StreamCollector(proc.stderr, watch_ready=True)
        try:
            if proc.stdin is not None:
                proc.stdin.write(cfg_bytes)
                proc.stdin.close()
        except OSError as exc:
            raise PerfettoStartupExecutionError(
                f"Failed writing Perfetto config to stdin: {exc}"
            ) from exc

        ready_deadline = time.monotonic() + clean_ready_timeout
        while not stderr_collector.ready_event.is_set():
            _require_handoff("capture_ready")
            rc = proc.poll()
            if rc is not None:
                stderr_collector.join(0.5)
                raise PerfettoStartupExecutionError(
                    f"perfetto_early_exit:{rc}: {stderr_collector.text().strip()}"
                )
            if time.monotonic() >= ready_deadline:
                raise PerfettoStartupExecutionError(
                    f"perfetto_ready_timeout after {clean_ready_timeout}s."
                )
            stderr_collector.ready_event.wait(timeout=clean_poll)

        capture_ready_at = _utc_now()
        if clean_warmup > 0:
            warmup_end = time.monotonic() + clean_warmup
            while time.monotonic() < warmup_end:
                _require_handoff("warmup")
                if proc.poll() is not None:
                    raise PerfettoStartupExecutionError(
                        f"perfetto_early_exit:{proc.returncode} during warmup."
                    )
                time.sleep(min(clean_poll, max(0.0, warmup_end - time.monotonic())))

        # Stage 3: Synchronized cold-start launch
        _require_handoff("launch")
        if proc.poll() is not None:
            raise PerfettoStartupExecutionError(
                f"perfetto_early_exit:{proc.returncode} before launch."
            )

        launch_argv = [
            "-s",
            clean_serial,
            "shell",
            "am",
            "start",
            "-W",
            "-S",
            "-n",
            clean_component,
        ]
        launch_started_at = _utc_now()
        try:
            launch_res = _guarded_run(
                launch_argv,
                stage="launch",
                timeout=clean_launch_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise PerfettoStartupExecutionError(
                f"launch_timeout after {clean_launch_timeout}s."
            ) from exc
        launch_completed_at = _utc_now()

        post_launch_rc = proc.poll()
        if post_launch_rc is not None:
            stderr_collector.join(0.5)
            detail = stderr_collector.text().strip()
            suffix = f": {detail}" if detail else ""
            raise PerfettoStartupExecutionError(
                f"perfetto_early_exit:{post_launch_rc} during launch{suffix}"
            )

        launch_stdout = _decode_stream(launch_res.stdout)
        launch_stderr = _decode_stream(launch_res.stderr)
        total_time_ms, launch_failure = parse_total_time_ms(
            launch_stdout, launch_stderr, launch_res.returncode
        )
        if total_time_ms is None or launch_failure is not None:
            raise PerfettoStartupExecutionError(
                f"Synchronized cold-start launch failed: {launch_failure}"
            )

        pidof_res = _guarded_run(
            ["-s", clean_serial, "shell", "pidof", "-s", clean_package],
            stage="post_launch_pid",
            timeout=10.0,
        )
        pid_match = (
            _PID_RE.match(_decode_stream(pidof_res.stdout)) if pidof_res.returncode == 0 else None
        )
        post_launch_pid = int(pid_match.group(1)) if pid_match is not None else None

        # Stage 4: Bounded Stop (wait for flush/exit with lease re-check)
        _require_handoff("stop_wait")
        stop_deadline = time.monotonic() + clean_stop_timeout
        while proc.poll() is None:
            if time.monotonic() >= stop_deadline:
                raise PerfettoStartupExecutionError(
                    f"perfetto_stop_timeout after {clean_stop_timeout}s."
                )
            time.sleep(clean_poll)
            if proc.poll() is None:
                _require_handoff("stop_wait")

        capture_stopped_at = _utc_now()
        stdout_collector.join(1.0)
        stderr_collector.join(1.0)
        perfetto_exit_code = proc.returncode
        perfetto_stdout = stdout_collector.text()
        perfetto_stderr = stderr_collector.text()
        if perfetto_exit_code != 0:
            raise PerfettoStartupExecutionError(
                f"perfetto_nonzero_exit:{perfetto_exit_code}: {perfetto_stderr.strip()}"
            )

        # Stage 5: Export + verified device cleanup
        host_trace_path = out_dir / _HOST_TRACE_FILENAME
        pull_res = _guarded_run(
            ["-s", clean_serial, "pull", device_trace_path, str(host_trace_path)],
            stage="export_pull",
            timeout=60.0,
        )
        if pull_res.returncode != 0 or not host_trace_path.is_file():
            raise PerfettoStartupExecutionError(
                f"trace_pull_failed (rc={pull_res.returncode}): {_decode_stream(pull_res.stderr).strip()}"
            )
        trace_sha256, trace_size = _sha256_file(host_trace_path)
        if trace_size <= 0:
            raise PerfettoStartupExecutionError("trace_empty: pulled trace file is 0 bytes.")
        exported_at = _utc_now()

        rm_res = _guarded_run(
            ["-s", clean_serial, "shell", "rm", "-f", device_trace_path],
            stage="export_cleanup_rm",
            timeout=10.0,
        )
        ls_res = _guarded_run(
            ["-s", clean_serial, "shell", "ls", device_trace_path],
            stage="export_cleanup_verify",
            timeout=10.0,
        )
        if rm_res.returncode != 0 or ls_res.returncode == 0:
            raise PerfettoStartupExecutionError(
                f"device_trace_cleanup_failed: {device_trace_path} still present (rm={rm_res.returncode}, ls={ls_res.returncode})."
            )
        device_trace_cleaned = True

        sha_sidecar_path = out_dir / _HOST_SHA_FILENAME
        _atomic_write_text(sha_sidecar_path, f"{trace_sha256}  {_HOST_TRACE_FILENAME}\n")

        assertions = [
            {
                "kind": "assert",
                "item_text": "Perfetto daemon preflight and capture lifecycle succeeded",
                "status": "passed",
                "evidence": f"traced={traced_state}, probes={probes_state}, perfetto_rc={perfetto_exit_code}",
            },
            {
                "kind": "assert",
                "item_text": "Synchronized cold-start launch recorded single positive TotalTime",
                "status": "passed",
                "evidence": f"total_time_ms={total_time_ms}, post_launch_pid={post_launch_pid}",
            },
            {
                "kind": "assert",
                "item_text": "Trace exported with verified SHA-256 and device trace removed",
                "status": "passed",
                "evidence": f"size_bytes={trace_size}, trace_sha256={trace_sha256}, verified_absent=True",
            },
        ]
        test_summary = {
            "task_status": "completed",
            "passed": len(assertions),
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        }

        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "operation": OPERATION,
            "recorded_at_utc": _utc_now(),
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "endpoint_identity": endpoint.identity,
            "package": clean_package,
            "component": clean_component,
            "pins": {
                "runner_version": __version__,
                "runner_sha": _resolve_runner_sha(),
                "case_pin": case_pin,
                "app_pin": app_pin,
            },
            "config": {
                "path": str(cfg_path),
                "filename": cfg_path.name,
                "format": clean_format,
                "size_bytes": len(cfg_bytes),
                "sha256": cfg_sha256,
            },
            "preflight": {
                "traced_state": traced_state,
                "traced_probes_state": probes_state,
                "perfetto_version": perfetto_version,
            },
            "lifecycle": {
                "capture_started_at_utc": capture_started_at,
                "capture_ready_at_utc": capture_ready_at,
                "launch_started_at_utc": launch_started_at,
                "launch_completed_at_utc": launch_completed_at,
                "capture_stopped_at_utc": capture_stopped_at,
                "exported_at_utc": exported_at,
            },
            "perfetto": {
                "device_trace_path": device_trace_path,
                "command": perfetto_argv,
                "session_id": stderr_collector.session_id,
                "exit_code": perfetto_exit_code,
                "stdout": perfetto_stdout,
                "stderr": perfetto_stderr,
            },
            "launch": {
                "command": launch_argv,
                "started_at_utc": launch_started_at,
                "completed_at_utc": launch_completed_at,
                "exit_code": launch_res.returncode,
                "timed_out": False,
                "stdout": launch_stdout,
                "stderr": launch_stderr,
                "total_time_ms": total_time_ms,
                "post_launch_pid": post_launch_pid,
                "valid": True,
                "failure_reason": None,
            },
            "export": {
                "trace_filename": _HOST_TRACE_FILENAME,
                "trace_sha256": trace_sha256,
                "sha256_sidecar": _HOST_SHA_FILENAME,
                "size_bytes": trace_size,
            },
            "device_cleanup": {
                "device_trace_path": device_trace_path,
                "removed": True,
                "verified_absent": True,
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)

        manifest_path = out_dir / _MANIFEST_FILENAME
        _atomic_write_json(manifest_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "perfetto_startup_trace": {
                "schema_version": SCHEMA_VERSION,
                "manifest_path": manifest_path.name,
                "manifest_sha256": report["report_sha256"],
                "trace_path": _HOST_TRACE_FILENAME,
                "trace_sha256": trace_sha256,
                "serial": clean_serial,
                "package": clean_package,
                "component": clean_component,
                "total_time_ms": total_time_ms,
                "post_launch_pid": post_launch_pid,
            },
        }
        _atomic_write_json(out_dir / _OUTCOME_FILENAME, run_outcome)
        succeeded = True

        return {
            "manifest_path": str(manifest_path),
            "manifest_sha256": report["report_sha256"],
            "trace_path": str(host_trace_path),
            "trace_sha256": trace_sha256,
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        _terminate_proc(proc)
        if stdout_collector is not None:
            stdout_collector.join(0.5)
        if stderr_collector is not None:
            stderr_collector.join(0.5)
        can_cleanup_device = (
            device_trace_started
            and not device_trace_cleaned
            and not lease_revoked
            and (not handoff_active or bool(active_lock.validate_handoff()))
        )
        if can_cleanup_device:
            try:
                active_transport.run(
                    ["-s", clean_serial, "shell", "rm", "-f", device_trace_path],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
            except (
                device_policy.DevicePolicyDenied,
                device_policy.LeftTestApp,
                EndpointUnreachable,
                OSError,
                subprocess.SubprocessError,
            ):
                pass
        cleanup_error: BaseException | None = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            active_lock.release()
        if not succeeded or cleanup_error is not None:
            _clear_stale_artifacts(out_dir)
        if cleanup_error is not None:
            raise cleanup_error


def verify_perfetto_startup_trace_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    component: str | None = None,
    expected_config_sha256: str | None = None,
) -> dict[str, Any]:
    """Fail-closed verify a persisted ``perfetto_startup_trace.json`` manifest and trace bytes."""
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("Perfetto trace verification requires an explicit non-empty serial.")
    if not isinstance(package, str) or not package.strip():
        raise ValueError("Perfetto trace verification requires an explicit non-empty package.")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Perfetto trace verification requires an explicit non-empty run_id.")

    path = Path(report_path)
    if not path.is_file():
        raise ValueError(f"Perfetto trace manifest missing or unreadable: {path}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Perfetto trace manifest unreadable: {exc}") from exc

    if not isinstance(report, dict):
        raise ValueError("Perfetto trace manifest must be a JSON object.")
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported Perfetto trace schema_version: {report.get('schema_version')!r}"
        )
    if report.get("operation") != OPERATION:
        raise ValueError(f"Unexpected Perfetto trace operation: {report.get('operation')!r}")

    recorded_sha = report.get("report_sha256")
    if not isinstance(recorded_sha, str) or recorded_sha != _canonical_report_sha256(report):
        raise ValueError("Perfetto trace manifest sha256 integrity mismatch.")

    if report.get("serial") != serial.strip():
        raise ValueError(
            f"Perfetto trace manifest serial mismatch: expected {serial.strip()!r}, got {report.get('serial')!r}"
        )
    if report.get("package") != package.strip():
        raise ValueError(
            f"Perfetto trace manifest package mismatch: expected {package.strip()!r}, got {report.get('package')!r}"
        )
    if report.get("run_id") != run_id.strip():
        raise ValueError(
            f"Perfetto trace manifest run_id mismatch: expected {run_id.strip()!r}, got {report.get('run_id')!r}"
        )
    if component is not None and report.get("component") != component:
        raise ValueError(
            f"Perfetto trace manifest component mismatch: expected {component!r}, got {report.get('component')!r}"
        )

    cfg = report.get("config")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("sha256"), str):
        raise ValueError("Perfetto trace manifest missing config sha256.")
    if expected_config_sha256 is not None and cfg["sha256"] != expected_config_sha256:
        raise ValueError(
            f"Perfetto trace manifest config sha256 mismatch: expected {expected_config_sha256!r}, got {cfg['sha256']!r}"
        )

    launch = report.get("launch")
    if not isinstance(launch, dict):
        raise ValueError("Perfetto trace manifest missing launch record.")
    parsed_ms, parsed_err = parse_total_time_ms(
        str(launch.get("stdout", "")),
        str(launch.get("stderr", "")),
        launch.get("exit_code"),
    )
    if parsed_ms is None or parsed_err is not None or launch.get("total_time_ms") != parsed_ms:
        raise ValueError("Perfetto trace manifest launch output disagrees with recorded TotalTime.")

    cleanup = report.get("device_cleanup")
    if not isinstance(cleanup, dict) or cleanup.get("verified_absent") is not True:
        raise ValueError("Perfetto trace manifest missing verified device trace cleanup.")

    perfetto = report.get("perfetto")
    if not isinstance(perfetto, dict) or perfetto.get("exit_code") != 0:
        raise ValueError("Perfetto trace manifest reports non-zero Perfetto exit code.")

    export = report.get("export")
    if not isinstance(export, dict):
        raise ValueError("Perfetto trace manifest missing export metadata.")
    trace_name = export.get("trace_filename")
    expected_trace_sha = export.get("trace_sha256")
    expected_size = export.get("size_bytes")
    if (
        not isinstance(trace_name, str)
        or "/" in trace_name
        or "\\" in trace_name
        or not isinstance(expected_trace_sha, str)
        or type(expected_size) is not int
        or expected_size <= 0
    ):
        raise ValueError("Perfetto trace manifest export metadata malformed.")

    trace_file = path.parent / trace_name
    if not trace_file.is_file():
        raise ValueError(f"Exported Perfetto trace file missing: {trace_file}")
    actual_sha, actual_size = _sha256_file(trace_file)
    if actual_size != expected_size or actual_sha != expected_trace_sha:
        raise ValueError("Exported Perfetto trace sha256 mismatch against manifest.")

    return report
