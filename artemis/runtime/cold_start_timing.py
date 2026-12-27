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
from decimal import Decimal, InvalidOperation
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
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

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


def _validate_ratio(value: float | None, name: str = "max_median_ratio") -> float | None:
    if value is None:
        return None
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not (0 < float(value) <= 10.0)
    ):
        raise ColdStartConfigError(f"{name} must be a finite number in (0, 10].")
    return float(value)


def _validate_optional_pin(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise ColdStartConfigError(f"{name} must be a non-empty single-line string.")
    return value.strip()


def _validate_sha256_pin(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value.strip()):
        raise ColdStartConfigError(f"{name} must be a 64-character lowercase hex SHA-256.")
    return value.strip()


def _derive_max_median_ms(base_median_ms: int | float, ratio: float) -> float:
    if (
        type(base_median_ms) not in (int, float)
        or not math.isfinite(base_median_ms)
        or float(base_median_ms) <= 0
    ):
        raise ValueError("Baseline median_ms must be a positive finite number.")
    clean_ratio = _validate_ratio(ratio)
    if clean_ratio is None:
        raise ValueError("max_median_ratio is required.")
    try:
        derived = float(Decimal(str(base_median_ms)) * Decimal(str(clean_ratio)))
    except InvalidOperation as exc:
        raise ValueError(f"Could not derive threshold from baseline median: {exc}") from exc
    if not math.isfinite(derived) or derived <= 0:
        raise ValueError("Derived max_median_ms must be a positive finite number.")
    return derived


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
    state_pin: str | None = None,
    max_median_ms: float | None = None,
    max_p90_ms: float | None = None,
    baseline_report: str | Path | None = None,
    max_median_ratio: float | None = None,
    baseline_sha256: str | None = None,
    baseline_app_pin: str | None = None,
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
    clean_case_pin = _validate_optional_pin(case_pin, "case_pin")
    clean_app_pin = _validate_optional_pin(app_pin, "app_pin")
    clean_state_pin = _validate_optional_pin(state_pin, "state_pin")
    clean_max_median = _validate_threshold(max_median_ms, "max_median_ms")
    clean_max_p90 = _validate_threshold(max_p90_ms, "max_p90_ms")
    clean_ratio = _validate_ratio(max_median_ratio)
    clean_baseline_sha256 = _validate_sha256_pin(baseline_sha256, "baseline_sha256")
    clean_baseline_app_pin = _validate_optional_pin(baseline_app_pin, "baseline_app_pin")

    if baseline_report is not None:
        if clean_ratio is None:
            raise ColdStartConfigError("baseline_report requires max_median_ratio.")
        if clean_max_median is not None:
            raise ColdStartConfigError(
                "baseline_report cannot be combined with explicit max_median_ms."
            )
    elif (
        clean_ratio is not None
        or clean_baseline_sha256 is not None
        or clean_baseline_app_pin is not None
    ):
        raise ColdStartConfigError(
            "max_median_ratio, baseline_sha256, and baseline_app_pin require baseline_report."
        )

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

    runner_sha = _resolve_runner_sha()
    baseline_binding: dict[str, Any] | None = None
    if baseline_report is not None:
        try:
            base_verified = _verify_paired_baseline(
                baseline_report,
                serial=clean_serial,
                package=clean_package,
                component=clean_component,
                endpoint_identity=endpoint.identity,
                runner_sha=runner_sha,
                case_pin=clean_case_pin,
                state_pin=clean_state_pin,
                requested_runs=clean_runs,
                current_run_id=effective_run_id,
                baseline_sha256=clean_baseline_sha256,
                baseline_app_pin=clean_baseline_app_pin,
            )
            base_median_ms = base_verified["summary"]["median_ms"]
            clean_max_median = _derive_max_median_ms(base_median_ms, clean_ratio or 0.0)
        except ValueError as exc:
            raise ColdStartConfigError(f"Invalid baseline_report: {exc}") from exc
        baseline_binding = {
            "baseline_report_sha256": base_verified["report_sha256"],
            "baseline_run_id": base_verified["run_id"],
            "baseline_app_pin": base_verified["pins"].get("app_pin"),
            "baseline_median_ms": base_median_ms,
            "max_median_ratio": clean_ratio,
            "derived_max_median_ms": clean_max_median,
            "units": UNITS,
            "median_method": MEDIAN_METHOD,
            "p90_method": P90_METHOD,
            "requested_runs": clean_runs,
        }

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
                "runner_sha": runner_sha,
                "case_pin": clean_case_pin,
                "app_pin": clean_app_pin,
                "state_pin": clean_state_pin,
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
        if baseline_binding is not None:
            report["baseline_binding"] = baseline_binding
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
                **({"baseline_binding": baseline_binding} if baseline_binding is not None else {}),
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


def _verify_paired_baseline(
    baseline_report_path: str | Path,
    *,
    serial: str,
    package: str,
    component: str,
    endpoint_identity: str,
    runner_sha: str | None,
    case_pin: str | None,
    state_pin: str | None,
    requested_runs: int,
    current_run_id: str,
    baseline_sha256: str | None = None,
    baseline_app_pin: str | None = None,
) -> dict[str, Any]:
    base_report = _verify_report_core(
        baseline_report_path,
        serial=serial,
        package=package,
        run_id=None,
        require_run_id=False,
        component=component,
        endpoint_identity=endpoint_identity,
        runner_sha=runner_sha,
        case_pin=case_pin,
        app_pin=baseline_app_pin,
        state_pin=state_pin,
        expected_sha256=baseline_sha256,
        expected_runs=requested_runs,
    )
    if base_report.get("run_id") == current_run_id:
        raise ValueError("Baseline report run_id must differ from the current run_id.")
    if base_report["pins"].get("runner_sha") != runner_sha:
        raise ValueError(
            f"Baseline report runner_sha mismatch: expected {runner_sha!r}, "
            f"got {base_report['pins'].get('runner_sha')!r}"
        )
    if base_report["pins"].get("case_pin") != case_pin:
        raise ValueError(
            f"Baseline report case_pin mismatch: expected {case_pin!r}, "
            f"got {base_report['pins'].get('case_pin')!r}"
        )
    base_state_pin = base_report["pins"].get("state_pin")
    if base_state_pin != state_pin:
        raise ValueError(
            f"Baseline report state_pin mismatch: expected {state_pin!r}, got {base_state_pin!r}"
        )
    if (
        base_report["summary"].get("status") != "passed"
        or base_report["test_summary"].get("failed") != 0
        or base_report["test_summary"].get("passed", 0) <= 0
    ):
        raise ValueError(
            "Baseline report did not pass: "
            f"status={base_report['summary'].get('status')!r}, "
            f"failed_assertions={base_report['test_summary'].get('failed')!r}"
        )
    if base_report["summary"].get("median_ms") is None:
        raise ValueError("Baseline report is missing median_ms.")
    return base_report


def _verify_baseline_binding_structure(
    binding: Any,
    *,
    report_run_id: str,
    requested_runs: int,
    params_max_median_ms: float | None,
) -> dict[str, Any]:
    if not isinstance(binding, dict):
        raise ValueError("Cold-start report baseline_binding must be a JSON object.")
    if binding.get("units") != UNITS:
        raise ValueError(f"Cold-start baseline_binding units mismatch: {binding.get('units')!r}")
    if binding.get("median_method") != MEDIAN_METHOD:
        raise ValueError(
            f"Cold-start baseline_binding median_method mismatch: {binding.get('median_method')!r}"
        )
    if binding.get("p90_method") != P90_METHOD:
        raise ValueError(
            f"Cold-start baseline_binding p90_method mismatch: {binding.get('p90_method')!r}"
        )
    if binding.get("requested_runs") != requested_runs:
        raise ValueError("Cold-start baseline_binding requested_runs mismatch.")
    base_run_id = binding.get("baseline_run_id")
    if not isinstance(base_run_id, str) or not base_run_id.strip() or base_run_id == report_run_id:
        raise ValueError("Cold-start baseline_binding baseline_run_id invalid or equals run_id.")
    base_sha = binding.get("baseline_report_sha256")
    if not isinstance(base_sha, str) or not _SHA256_RE.fullmatch(base_sha):
        raise ValueError("Cold-start baseline_binding baseline_report_sha256 invalid.")
    derived = _derive_max_median_ms(
        binding.get("baseline_median_ms"),
        binding.get("max_median_ratio"),
    )
    if binding.get("derived_max_median_ms") != derived:
        raise ValueError(
            "Cold-start baseline_binding derived_max_median_ms disagrees with baseline_median_ms * max_median_ratio."
        )
    if params_max_median_ms != derived:
        raise ValueError(
            "Cold-start report parameters.max_median_ms disagrees with baseline_binding.derived_max_median_ms."
        )
    return binding


def _verify_report_core(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str | None,
    require_run_id: bool,
    component: str | None = None,
    endpoint_identity: str | None = None,
    runner_sha: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    state_pin: str | None = None,
    expected_sha256: str | None = None,
    expected_runs: int | None = None,
    expected_max_median_ms: float | None = None,
    expected_max_p90_ms: float | None = None,
    baseline_report_path: str | Path | None = None,
    baseline_sha256: str | None = None,
    baseline_app_pin: str | None = None,
    max_median_ratio: float | None = None,
) -> dict[str, Any]:
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("Cold-start report verification requires an explicit non-empty serial.")
    if not isinstance(package, str) or not package.strip():
        raise ValueError("Cold-start report verification requires an explicit non-empty package.")
    if require_run_id and (not isinstance(run_id, str) or not run_id.strip()):
        raise ValueError("Cold-start report verification requires an explicit non-empty run_id.")
    expected_serial = serial.strip()
    expected_package = package.strip()
    expected_run_id = run_id.strip() if isinstance(run_id, str) and run_id.strip() else None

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
    if report.get("units") != UNITS:
        raise ValueError(f"Unsupported cold-start units: {report.get('units')!r}")
    if report.get("median_method") != MEDIAN_METHOD:
        raise ValueError(f"Unsupported cold-start median_method: {report.get('median_method')!r}")
    if report.get("p90_method") != P90_METHOD:
        raise ValueError(f"Unsupported cold-start p90_method: {report.get('p90_method')!r}")

    recorded_sha = report.get("report_sha256")
    expected_sha = _canonical_report_sha256(report)
    if not isinstance(recorded_sha, str) or recorded_sha != expected_sha:
        raise ValueError("Cold-start report sha256 integrity mismatch.")
    if expected_sha256 is not None:
        clean_expected_sha = _validate_sha256_pin(expected_sha256, "expected_sha256")
        if recorded_sha != clean_expected_sha:
            raise ValueError(
                f"Cold-start report report_sha256 mismatch: expected {clean_expected_sha!r}, got {recorded_sha!r}"
            )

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
    if endpoint_identity is not None and report.get("endpoint_identity") != endpoint_identity:
        raise ValueError(
            "Cold-start report endpoint_identity mismatch: "
            f"expected {endpoint_identity!r}, got {report.get('endpoint_identity')!r}"
        )
    report_run_id = report.get("run_id")
    if not isinstance(report_run_id, str) or not report_run_id.strip():
        raise ValueError("Cold-start report missing non-empty run_id.")
    if expected_run_id is not None and report_run_id != expected_run_id:
        raise ValueError(
            f"Cold-start report run_id mismatch: expected {expected_run_id!r}, got {report_run_id!r}"
        )

    pins = report.get("pins")
    if not isinstance(pins, dict):
        raise ValueError("Cold-start report missing pins object.")
    if runner_sha is not None and pins.get("runner_sha") != runner_sha:
        raise ValueError(
            f"Cold-start report runner_sha mismatch: expected {runner_sha!r}, got {pins.get('runner_sha')!r}"
        )
    if case_pin is not None and pins.get("case_pin") != case_pin:
        raise ValueError(
            f"Cold-start report case_pin mismatch: expected {case_pin!r}, got {pins.get('case_pin')!r}"
        )
    if app_pin is not None and pins.get("app_pin") != app_pin:
        raise ValueError(
            f"Cold-start report app_pin mismatch: expected {app_pin!r}, got {pins.get('app_pin')!r}"
        )
    if state_pin is not None and pins.get("state_pin") != state_pin:
        raise ValueError(
            f"Cold-start report state_pin mismatch: expected {state_pin!r}, got {pins.get('state_pin')!r}"
        )

    params = report.get("parameters")
    rows = report.get("rows")
    summary = report.get("summary")
    if not isinstance(params, dict) or not isinstance(rows, list) or not isinstance(summary, dict):
        raise ValueError("Cold-start report missing parameters, rows, or summary.")

    requested_runs = _validate_runs(params.get("requested_runs"))
    if expected_runs is not None:
        clean_expected_runs = _validate_runs(expected_runs)
        if requested_runs != clean_expected_runs:
            raise ValueError(
                f"Cold-start report requested_runs mismatch: expected {clean_expected_runs}, got {requested_runs}"
            )
    if len(rows) != requested_runs:
        raise ValueError(f"Cold-start report row count {len(rows)} != requested {requested_runs}.")

    params_max_median_ms = _validate_threshold(params.get("max_median_ms"), "max_median_ms")
    params_max_p90_ms = _validate_threshold(params.get("max_p90_ms"), "max_p90_ms")
    if expected_max_median_ms is not None:
        clean_expected_median = _validate_threshold(
            expected_max_median_ms, "expected_max_median_ms"
        )
        if params_max_median_ms != clean_expected_median:
            raise ValueError(
                f"Cold-start report max_median_ms mismatch: expected {clean_expected_median}, got {params_max_median_ms}"
            )
    if expected_max_p90_ms is not None:
        clean_expected_p90 = _validate_threshold(expected_max_p90_ms, "expected_max_p90_ms")
        if params_max_p90_ms != clean_expected_p90:
            raise ValueError(
                f"Cold-start report max_p90_ms mismatch: expected {clean_expected_p90}, got {params_max_p90_ms}"
            )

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

    expected_assertions, expected_test_summary = _evaluate_assertions(
        requested_runs=requested_runs,
        valid_values=recomputed_valid,
        failed_rows=failed_rows,
        stats=recomputed_stats,
        max_median_ms=params_max_median_ms,
        max_p90_ms=params_max_p90_ms,
    )
    expected_summary_status = "passed" if expected_test_summary["failed"] == 0 else "failed"
    if summary.get("status") != expected_summary_status:
        raise ValueError(
            "Cold-start report summary.status disagrees with verified assertions: "
            f"expected {expected_summary_status!r}, got {summary.get('status')!r}"
        )
    if report.get("assertions") != expected_assertions:
        raise ValueError("Cold-start report assertions disagree with verified evidence.")
    if report.get("test_summary") != expected_test_summary:
        raise ValueError("Cold-start report test_summary disagrees with verified evidence.")

    raw_binding = report.get("baseline_binding")
    verified_binding: dict[str, Any] | None = None
    if raw_binding is not None:
        verified_binding = _verify_baseline_binding_structure(
            raw_binding,
            report_run_id=report_run_id,
            requested_runs=requested_runs,
            params_max_median_ms=params_max_median_ms,
        )

    baseline_requested = any(
        item is not None
        for item in (baseline_report_path, baseline_sha256, baseline_app_pin, max_median_ratio)
    )
    if baseline_requested:
        if verified_binding is None:
            raise ValueError("Cold-start report missing baseline_binding.")
        if baseline_sha256 is not None:
            clean_bsha = _validate_sha256_pin(baseline_sha256, "baseline_sha256")
            if verified_binding["baseline_report_sha256"] != clean_bsha:
                raise ValueError("Cold-start report baseline_report_sha256 mismatch.")
        if (
            baseline_app_pin is not None
            and verified_binding.get("baseline_app_pin") != baseline_app_pin
        ):
            raise ValueError("Cold-start report baseline_app_pin mismatch.")
        if max_median_ratio is not None:
            clean_ratio = _validate_ratio(max_median_ratio)
            if verified_binding["max_median_ratio"] != clean_ratio:
                raise ValueError("Cold-start report max_median_ratio mismatch.")
        if baseline_report_path is not None:
            base_verified = _verify_paired_baseline(
                baseline_report_path,
                serial=expected_serial,
                package=expected_package,
                component=str(report.get("component") or ""),
                endpoint_identity=str(report.get("endpoint_identity") or ""),
                runner_sha=pins.get("runner_sha"),
                case_pin=pins.get("case_pin"),
                state_pin=pins.get("state_pin"),
                requested_runs=requested_runs,
                current_run_id=report_run_id,
                baseline_sha256=baseline_sha256,
                baseline_app_pin=baseline_app_pin,
            )
            if verified_binding["baseline_report_sha256"] != base_verified["report_sha256"]:
                raise ValueError(
                    "Cold-start report baseline_report_sha256 does not match baseline."
                )
            if verified_binding["baseline_run_id"] != base_verified["run_id"]:
                raise ValueError("Cold-start report baseline_run_id does not match baseline.")
            if verified_binding.get("baseline_app_pin") != base_verified["pins"].get("app_pin"):
                raise ValueError("Cold-start report baseline_app_pin does not match baseline.")
            if verified_binding["baseline_median_ms"] != base_verified["summary"]["median_ms"]:
                raise ValueError("Cold-start report baseline_median_ms does not match baseline.")

    return report


def verify_cold_start_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    component: str | None = None,
    endpoint_identity: str | None = None,
    runner_sha: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    state_pin: str | None = None,
    expected_sha256: str | None = None,
    expected_runs: int | None = None,
    expected_max_median_ms: float | None = None,
    expected_max_p90_ms: float | None = None,
    baseline_report_path: str | Path | None = None,
    baseline_sha256: str | None = None,
    baseline_app_pin: str | None = None,
    max_median_ratio: float | None = None,
) -> dict[str, Any]:
    """Load and fail-closed verify a persisted ``cold_start_timing.json`` report."""
    return _verify_report_core(
        report_path,
        serial=serial,
        package=package,
        run_id=run_id,
        require_run_id=True,
        component=component,
        endpoint_identity=endpoint_identity,
        runner_sha=runner_sha,
        case_pin=case_pin,
        app_pin=app_pin,
        state_pin=state_pin,
        expected_sha256=expected_sha256,
        expected_runs=expected_runs,
        expected_max_median_ms=expected_max_median_ms,
        expected_max_p90_ms=expected_max_p90_ms,
        baseline_report_path=baseline_report_path,
        baseline_sha256=baseline_sha256,
        baseline_app_pin=baseline_app_pin,
        max_median_ratio=max_median_ratio,
    )
