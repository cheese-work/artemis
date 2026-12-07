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

"""Host-side exact-serial cold-start timing measurement and verification (CHE-11641).

Runs bounded ``adb -s <serial> shell am start -W -S -n <component>`` attempts
through :class:`~artemis.runtime.endpoint_transport.EndpointTransport` under
:class:`~artemis.runtime.device_lock.DeviceExecutionLock` and
:mod:`~artemis.runtime.device_policy`, emits a versioned integrity-checked
report, and produces deterministic native ``test_summary`` assertions separate
from any LLM prose.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
from typing import Any
import uuid

from artemis._version import __version__
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbTarget
from artemis.runtime.device_lock import (
    LEASE_HANDOFF_ENV,
    MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
    DeviceBusyError,
    DeviceExecutionLock,
)
from artemis.runtime.endpoint_transport import EndpointTransport, EndpointUnreachable
from artemis.runtime.run_device_binding import RunDeviceBinding

SCHEMA_VERSION = "artemis.cold_start_timing.v1"
OPERATION = "am_start_cold_timing"
UNITS = "ms"
MEDIAN_METHOD = "standard_midpoint"
P90_METHOD = "nearest_rank"
DEFAULT_RUNS = 10
DEFAULT_TIMEOUT_SECONDS = 30.0

_MIN_RUNS = 1
_MAX_RUNS = 100
_MIN_TIMEOUT_SECONDS = 0.1
_MAX_TIMEOUT_SECONDS = 300.0

_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_ACTIVITY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_$]*)+$")

_ERROR_LINE_RE = re.compile(r"^\s*(Error\b|Exception occurred\b|SecurityException\b)")
_NOT_STARTED_RE = re.compile(r"^\s*Warning:\s*Activity not started\b")
_STATUS_LINE_RE = re.compile(r"^\s*Status:\s*(.+?)\s*$")
_LAUNCH_STATE_RE = re.compile(r"^\s*LaunchState:\s*(.+?)\s*$")
_TOTAL_TIME_MENTION_RE = re.compile(r"\bTotalTime\b", re.IGNORECASE)
_TOTAL_TIME_STRICT_RE = re.compile(r"^\s*TotalTime:\s*([0-9]+)\s*$")


class ColdStartConfigError(ValueError):
    """Invalid or unsafe cold-start timing invocation parameters."""


class ColdStartAuthorizationError(RuntimeError):
    """Missing, stale, denied, or mismatched device/lease/policy authorization."""


def _validate_serial(serial: str) -> str:
    if not isinstance(serial, str) or not _SERIAL_RE.fullmatch(serial):
        raise ColdStartConfigError(
            "Explicit canonical device serial required (no whitespace or shell fragments)."
        )
    return serial


def _validate_package(package: str) -> str:
    if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
        raise ColdStartConfigError("Explicit valid Android package name required.")
    return package


def _validate_component(component: str, package: str) -> str:
    if not isinstance(component, str) or component.count("/") != 1:
        raise ColdStartConfigError(
            "Explicit launcher component '<package>/<fully.qualified.Activity>' required."
        )
    comp_pkg, activity = component.split("/", 1)
    if comp_pkg != package:
        raise ColdStartConfigError(
            f"Component package '{comp_pkg}' does not match locked package '{package}'."
        )
    if not _ACTIVITY_RE.fullmatch(activity):
        raise ColdStartConfigError(
            "Component activity must be a fully qualified class name (no leading dot or shell tokens)."
        )
    return component


def _validate_runs(runs: int) -> int:
    if type(runs) is not int or not (_MIN_RUNS <= runs <= _MAX_RUNS):
        raise ColdStartConfigError(f"runs must be an integer between {_MIN_RUNS} and {_MAX_RUNS}.")
    return runs


def _validate_timeout(timeout_seconds: float) -> float:
    if (
        type(timeout_seconds) not in (int, float)
        or not math.isfinite(timeout_seconds)
        or not (_MIN_TIMEOUT_SECONDS <= float(timeout_seconds) <= _MAX_TIMEOUT_SECONDS)
    ):
        raise ColdStartConfigError(
            f"timeout_seconds must be between {_MIN_TIMEOUT_SECONDS} and {_MAX_TIMEOUT_SECONDS}."
        )
    return float(timeout_seconds)


def _validate_threshold(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or float(value) <= 0:
        raise ColdStartConfigError(f"{name} must be a positive finite number.")
    return float(value)


def _decode_stream(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def parse_total_time_ms(stdout: str, stderr: str, exit_code: int) -> tuple[int | None, str | None]:
    """Parse and validate a single positive integer ``TotalTime`` from ``am start -W -S`` output."""
    if type(exit_code) is not int or exit_code != 0:
        return None, f"nonzero_exit:{exit_code}"

    combined_lines = stdout.splitlines() + stderr.splitlines()
    for line in combined_lines:
        if _ERROR_LINE_RE.match(line):
            return None, "launch_error"
        if _NOT_STARTED_RE.match(line):
            return None, "activity_not_started"

    total_times: list[int] = []
    for line in stdout.splitlines():
        status_match = _STATUS_LINE_RE.match(line)
        if status_match and status_match.group(1).strip().lower() != "ok":
            return None, f"non_ok_status:{status_match.group(1).strip()}"

        state_match = _LAUNCH_STATE_RE.match(line)
        if state_match and state_match.group(1).strip().lower() != "cold":
            return None, f"non_cold_launch_state:{state_match.group(1).strip()}"

        if _TOTAL_TIME_MENTION_RE.search(line):
            strict = _TOTAL_TIME_STRICT_RE.match(line)
            if strict is None:
                return None, "malformed_total_time"
            parsed = int(strict.group(1))
            if parsed <= 0:
                return None, "malformed_total_time"
            total_times.append(parsed)

    if not total_times:
        return None, "missing_total_time"
    if len(total_times) > 1:
        return None, "duplicate_total_time"
    return total_times[0], None


def compute_timing_stats(values: Sequence[int]) -> dict[str, int | float]:
    """Compute min, max, standard-midpoint median, and nearest-rank p90 in milliseconds."""
    if not values or any(type(v) is not int or v <= 0 for v in values):
        raise ValueError("compute_timing_stats requires a non-empty sequence of positive ints.")
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    median_ms = float(ordered[mid]) if n % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2.0
    p90_index = math.ceil(0.90 * n) - 1
    return {
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
        "median_ms": median_ms,
        "p90_ms": ordered[p90_index],
    }


def _canonical_report_sha256(report: Mapping[str, Any]) -> str:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _clear_stale_artifacts(out_dir: Path) -> None:
    if not out_dir.is_dir():
        return
    for name in ("cold_start_timing.json", "run_outcome.json"):
        (out_dir / name).unlink(missing_ok=True)


def _resolve_runner_sha() -> str | None:
    repo_root = Path(__file__).resolve().parents[2]
    deployed = repo_root / "DEPLOYED_SHA"
    if deployed.is_file():
        try:
            text = deployed.read_text(encoding="utf-8").strip()
            if text:
                return text.splitlines()[0].strip()
        except OSError:
            pass
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _evaluate_assertions(
    *,
    requested_runs: int,
    valid_values: Sequence[int],
    failed_rows: int,
    stats: Mapping[str, int | float] | None,
    max_median_ms: float | None,
    max_p90_ms: float | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    assertions: list[dict[str, Any]] = []
    failed_items: list[dict[str, str]] = []

    all_valid = len(valid_values) == requested_runs and failed_rows == 0
    row_item_text = f"All {requested_runs} cold-start rows valid with single TotalTime"
    row_evidence = (
        f"valid_rows={len(valid_values)}/{requested_runs}, failed_rows={failed_rows}, units={UNITS}"
    )
    assertions.append(
        {
            "kind": "assert",
            "item_text": row_item_text,
            "status": "passed" if all_valid else "failed",
            "evidence": row_evidence,
        }
    )
    if not all_valid:
        failed_items.append(
            {"kind": "assert", "item_text": row_item_text, "evidence": row_evidence}
        )

    if max_median_ms is not None:
        item_text = f"Cold-start median ({MEDIAN_METHOD}) <= {max_median_ms} {UNITS}"
        if stats is not None and float(stats["median_ms"]) <= max_median_ms:
            assertions.append(
                {
                    "kind": "assert",
                    "item_text": item_text,
                    "status": "passed",
                    "evidence": f"median_ms={stats['median_ms']} <= {max_median_ms}",
                }
            )
        else:
            observed = "unavailable" if stats is None else str(stats["median_ms"])
            ev = f"median_ms={observed} exceeds threshold {max_median_ms}"
            assertions.append(
                {"kind": "assert", "item_text": item_text, "status": "failed", "evidence": ev}
            )
            failed_items.append({"kind": "assert", "item_text": item_text, "evidence": ev})

    if max_p90_ms is not None:
        item_text = f"Cold-start p90 ({P90_METHOD}) <= {max_p90_ms} {UNITS}"
        if stats is not None and float(stats["p90_ms"]) <= max_p90_ms:
            assertions.append(
                {
                    "kind": "assert",
                    "item_text": item_text,
                    "status": "passed",
                    "evidence": f"p90_ms={stats['p90_ms']} <= {max_p90_ms}",
                }
            )
        else:
            observed = "unavailable" if stats is None else str(stats["p90_ms"])
            ev = f"p90_ms={observed} exceeds threshold {max_p90_ms}"
            assertions.append(
                {"kind": "assert", "item_text": item_text, "status": "failed", "evidence": ev}
            )
            failed_items.append({"kind": "assert", "item_text": item_text, "evidence": ev})

    passed_count = sum(1 for item in assertions if item["status"] == "passed")
    failed_count = len(failed_items)
    test_summary = {
        "task_status": "completed",
        "passed": passed_count,
        "failed": failed_count,
        "inconclusive": 0,
        "unchecked": 0,
        "retired": 0,
        "failed_items": failed_items,
        "retired_items": [],
    }
    return assertions, test_summary


def measure_cold_start(
    *,
    serial: str,
    package: str,
    component: str,
    runs: int = DEFAULT_RUNS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    output_dir: Path,
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    max_median_ms: float | None = None,
    max_p90_ms: float | None = None,
    require_lease_handoff: bool = False,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
) -> dict[str, Any]:
    """Execute host-side exact-serial cold-start measurements inside the Artemis lifecycle."""
    out_dir = Path(output_dir)
    _clear_stale_artifacts(out_dir)

    if os.getenv("ARTEMIS_CHAT_SESSION_ID"):
        raise ColdStartConfigError("cold-start timing does not support chat sessions.")

    clean_serial = _validate_serial(serial)
    clean_package = _validate_package(package)
    clean_component = _validate_component(component, clean_package)
    clean_runs = _validate_runs(runs)
    clean_timeout = _validate_timeout(timeout_seconds)
    clean_max_median = _validate_threshold(max_median_ms, "max_median_ms")
    clean_max_p90 = _validate_threshold(max_p90_ms, "max_p90_ms")

    effective_session_id = (
        session_id or os.getenv("ARTEMIS_SESSION_ID") or str(uuid.uuid4())
    ).strip()
    effective_run_id = (run_id or effective_session_id).strip()
    if not effective_session_id or not effective_run_id:
        raise ColdStartConfigError("run_id and session_id must be non-empty.")

    handoff_env = os.getenv(LEASE_HANDOFF_ENV)
    handoff_active = bool(handoff_env)
    if require_lease_handoff and not handoff_active:
        raise ColdStartAuthorizationError(
            f"{LEASE_HANDOFF_ENV} is required for broker-admitted cold-start timing."
        )

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise ColdStartAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"cold-start timing: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None

    try:
        try:
            acquire_kwargs: dict[str, Any] = {"blocking": False}
            if handoff_active:
                acquire_kwargs["admission_timeout"] = MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS
            active_lock.acquire(**acquire_kwargs)
        except DeviceBusyError as exc:
            raise ColdStartAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise ColdStartAuthorizationError(f"Could not evaluate device policy: {exc}") from exc

        argv = ["-s", clean_serial, "shell", "am", "start", "-W", "-S", "-n", clean_component]
        rows: list[dict[str, Any]] = []
        valid_values: list[int] = []

        for row_index in range(1, clean_runs + 1):
            if handoff_active and not active_lock.validate_handoff():
                raise ColdStartAuthorizationError(
                    "Broker execution lease handoff is no longer admitted."
                )
            try:
                completed = active_transport.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=clean_timeout,
                    check=False,
                )
            except (
                device_policy.DevicePolicyDenied,
                device_policy.LeftTestApp,
                EndpointUnreachable,
                OSError,
            ) as exc:
                raise ColdStartAuthorizationError(str(exc)) from exc
            except subprocess.TimeoutExpired as exc:
                rows.append(
                    {
                        "row_index": row_index,
                        "command": list(argv),
                        "exit_code": None,
                        "timed_out": True,
                        "stdout": _decode_stream(exc.stdout),
                        "stderr": _decode_stream(exc.stderr),
                        "total_time_ms": None,
                        "valid": False,
                        "failure_reason": "timeout",
                    }
                )
                continue

            stdout_text = _decode_stream(completed.stdout)
            stderr_text = _decode_stream(completed.stderr)
            total_ms, failure_reason = parse_total_time_ms(
                stdout_text, stderr_text, completed.returncode
            )
            is_valid = total_ms is not None and failure_reason is None
            if is_valid and total_ms is not None:
                valid_values.append(total_ms)
            rows.append(
                {
                    "row_index": row_index,
                    "command": list(argv),
                    "exit_code": completed.returncode,
                    "timed_out": False,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    "total_time_ms": total_ms,
                    "valid": is_valid,
                    "failure_reason": failure_reason,
                }
            )

        failed_rows = clean_runs - len(valid_values)
        stats = (
            compute_timing_stats(valid_values)
            if len(valid_values) == clean_runs and failed_rows == 0
            else None
        )
        assertions, test_summary = _evaluate_assertions(
            requested_runs=clean_runs,
            valid_values=valid_values,
            failed_rows=failed_rows,
            stats=stats,
            max_median_ms=clean_max_median,
            max_p90_ms=clean_max_p90,
        )
        summary_status = "passed" if test_summary["failed"] == 0 else "failed"

        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "operation": OPERATION,
            "recorded_at_utc": datetime.now(UTC).isoformat(),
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
            "parameters": {
                "requested_runs": clean_runs,
                "timeout_seconds": clean_timeout,
                "max_median_ms": clean_max_median,
                "max_p90_ms": clean_max_p90,
                "require_lease_handoff": bool(require_lease_handoff),
            },
            "units": UNITS,
            "median_method": MEDIAN_METHOD,
            "p90_method": P90_METHOD,
            "rows": rows,
            "summary": {
                "status": summary_status,
                "requested_runs": clean_runs,
                "collected_rows": len(rows),
                "valid_rows": len(valid_values),
                "failed_rows": failed_rows,
                "min_ms": stats["min_ms"] if stats is not None else None,
                "max_ms": stats["max_ms"] if stats is not None else None,
                "median_ms": stats["median_ms"] if stats is not None else None,
                "p90_ms": stats["p90_ms"] if stats is not None else None,
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)

        report_path = out_dir / "cold_start_timing.json"
        _atomic_write_json(report_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "cold_start_timing": {
                "schema_version": SCHEMA_VERSION,
                "report_path": report_path.name,
                "report_sha256": report["report_sha256"],
                "serial": clean_serial,
                "package": clean_package,
                "component": clean_component,
                "summary": report["summary"],
            },
        }
        _atomic_write_json(out_dir / "run_outcome.json", run_outcome)

        return {
            "report_path": str(report_path),
            "report_sha256": report["report_sha256"],
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            active_lock.release()
        if cleanup_error is not None:
            _clear_stale_artifacts(out_dir)
            raise cleanup_error


def verify_cold_start_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    component: str | None = None,
) -> dict[str, Any]:
    """Load and fail-closed verify a persisted ``cold_start_timing.json`` report."""
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("Cold-start report verification requires an explicit non-empty serial.")
    if not isinstance(package, str) or not package.strip():
        raise ValueError("Cold-start report verification requires an explicit non-empty package.")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Cold-start report verification requires an explicit non-empty run_id.")
    expected_serial = serial.strip()
    expected_package = package.strip()
    expected_run_id = run_id.strip()

    path = Path(report_path)
    if not path.is_file():
        raise ValueError(f"Cold-start report missing or unreadable: {path}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cold-start report unreadable: {exc}") from exc

    if not isinstance(report, dict):
        raise ValueError("Cold-start report must be a JSON object.")
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported cold-start schema_version: {report.get('schema_version')!r}")
    if report.get("operation") != OPERATION:
        raise ValueError(f"Unexpected cold-start operation: {report.get('operation')!r}")

    recorded_sha = report.get("report_sha256")
    expected_sha = _canonical_report_sha256(report)
    if not isinstance(recorded_sha, str) or recorded_sha != expected_sha:
        raise ValueError("Cold-start report sha256 integrity mismatch.")

    if report.get("serial") != expected_serial:
        raise ValueError(
            f"Cold-start report serial mismatch: expected {expected_serial!r}, got {report.get('serial')!r}"
        )
    if report.get("package") != expected_package:
        raise ValueError(
            f"Cold-start report package mismatch: expected {expected_package!r}, got {report.get('package')!r}"
        )
    if component is not None and report.get("component") != component:
        raise ValueError(
            f"Cold-start report component mismatch: expected {component!r}, got {report.get('component')!r}"
        )
    if report.get("run_id") != expected_run_id:
        raise ValueError(
            f"Cold-start report run_id mismatch: expected {expected_run_id!r}, got {report.get('run_id')!r}"
        )

    params = report.get("parameters")
    rows = report.get("rows")
    summary = report.get("summary")
    if not isinstance(params, dict) or not isinstance(rows, list) or not isinstance(summary, dict):
        raise ValueError("Cold-start report missing parameters, rows, or summary.")

    requested_runs = _validate_runs(params.get("requested_runs"))
    if len(rows) != requested_runs:
        raise ValueError(f"Cold-start report row count {len(rows)} != requested {requested_runs}.")

    recomputed_valid: list[int] = []
    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or row.get("row_index") != idx:
            raise ValueError(f"Cold-start report row {idx} malformed.")
        if row.get("timed_out") is True:
            if row.get("valid") is not False or row.get("total_time_ms") is not None:
                raise ValueError(f"Cold-start report row {idx} timeout fields inconsistent.")
            continue
        stdout_text = row.get("stdout")
        stderr_text = row.get("stderr")
        exit_code = row.get("exit_code")
        if not isinstance(stdout_text, str) or not isinstance(stderr_text, str):
            raise ValueError(f"Cold-start report row {idx} missing raw stdout/stderr.")
        parsed_ms, parsed_err = parse_total_time_ms(stdout_text, stderr_text, exit_code)
        expected_valid = parsed_ms is not None and parsed_err is None
        if (
            row.get("valid") is not expected_valid
            or row.get("total_time_ms") != parsed_ms
            or row.get("failure_reason") != parsed_err
        ):
            raise ValueError(f"Cold-start report row {idx} disagrees with raw output.")
        if expected_valid and parsed_ms is not None:
            recomputed_valid.append(parsed_ms)

    failed_rows = requested_runs - len(recomputed_valid)
    recomputed_stats = (
        compute_timing_stats(recomputed_valid)
        if len(recomputed_valid) == requested_runs and failed_rows == 0
        else None
    )
    expected_summary_fields = {
        "requested_runs": requested_runs,
        "collected_rows": len(rows),
        "valid_rows": len(recomputed_valid),
        "failed_rows": failed_rows,
        "min_ms": recomputed_stats["min_ms"] if recomputed_stats is not None else None,
        "max_ms": recomputed_stats["max_ms"] if recomputed_stats is not None else None,
        "median_ms": recomputed_stats["median_ms"] if recomputed_stats is not None else None,
        "p90_ms": recomputed_stats["p90_ms"] if recomputed_stats is not None else None,
    }
    for key, expected_val in expected_summary_fields.items():
        if summary.get(key) != expected_val:
            raise ValueError(f"Cold-start report summary field '{key}' disagrees with raw rows.")

    _, expected_test_summary = _evaluate_assertions(
        requested_runs=requested_runs,
        valid_values=recomputed_valid,
        failed_rows=failed_rows,
        stats=recomputed_stats,
        max_median_ms=_validate_threshold(params.get("max_median_ms"), "max_median_ms"),
        max_p90_ms=_validate_threshold(params.get("max_p90_ms"), "max_p90_ms"),
    )
    if report.get("test_summary") != expected_test_summary:
        raise ValueError("Cold-start report test_summary disagrees with verified evidence.")

    return report
