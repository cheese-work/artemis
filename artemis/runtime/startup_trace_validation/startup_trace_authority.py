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

"""Live authenticated CLI collector and validator for `che11395.device_admission.v1` (CHE-11805).

Implements Sol's host-development contract `che11395-admission-producer-contract-v1.md`
(attachment `01a25490-bd45-71c1-aa38-c0adfcb13478`, SHA-256
`5c7da759018cc55f55ea2f709ab2c4ffdd304919d6879fc8298a8c53f20ff698`):
- Never treats supplied JSON files, editable metadata, or prose regexes as self-authorizing.
- Fetches the dedicated Sol thread root live via task-injected `$MULTICA_CLI_PATH`:
  `"$MULTICA_CLI_PATH" issue comment list <issue-id> --thread <root-id> --tail 1 --output json`
  and active runs via:
  `"$MULTICA_CLI_PATH" issue runs <issue-id> --active --output json`
  plus DLP-1 broker `device-lease status`.
- Rejects duplicate JSON keys, unknown schemas, wrong author, `revision != 1`, deleted records,
  any reply in the dedicated authority thread, wildcard `allowed_operations`, copied pool refs
  in `operator_readback`, collection > 5s, backward monotonic/wall clocks, and future or > 5s
  stale source observations.
- Keeps missing external producers (`authenticated_operator_window_exporter` and
  `runner_per_operation_structured_authority_hook`) explicitly fail-closed `BLOCKED`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import uuid

SOL_AGENT_ID = "5cd75ce5-d323-4004-9779-7e2ccf16bde4"
DEVICE_ADMISSION_SCHEMA_V1 = "che11395.device_admission.v1"
LIVE_AUTHORITY_RECEIPT_SCHEMA_V1 = "che11395.live_authority_receipt.v1"
STANDING_POLICY_ISSUE_KEY = "CHE-9610"
STANDING_APPROVAL_DM_SOURCE_ID = "01a20ddf-4deb-7e62-8494-9f286b0f8aaf"
STANDING_RESTRICTED_SERIALS: frozenset[str] = frozenset({"500c592"})
AUTHORITY_MAX_FRESHNESS_SECONDS = 5.0
DEFAULT_DEVICE_LEASE_BIN = "/home/congvc/.local/bin/device-lease"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OBSERVED_AT_STDERR_RE = re.compile(r"Observed at (\S+?)\.\s*$", re.MULTILINE)

REQUIRED_RUNNER_AUTHORITY_STAGES: tuple[str, ...] = (
    "preflight",
    "perfetto_start",
    "am_start_launch",
    "perfetto_stop_pull",
    "device_cleanup",
)

# Empty until an independently reviewed `cheese-work/artemis` runner revision implements
# per-operation `che11395.device_admission.v1` hooks; prevents caller-fabricated
# `structured_authority_checks` from clearing the missing-producer block in production.
VERIFIED_RUNNER_AUTHORITY_HOOK_SHAS: frozenset[str] = frozenset()

CliRunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]
ClockPairFn = Callable[[], tuple[float, int]]


class AdmissionAuthorityError(ValueError):
    """Raised when strict `che11395.device_admission.v1` JSON parsing fails."""


def _default_clock_pair() -> tuple[float, int]:
    return (time.time(), time.monotonic_ns())


def _default_cli_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=AUTHORITY_MAX_FRESHNESS_SECONDS,
        check=False,
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_str(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _epoch_to_utc_iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=UTC).isoformat()


def _parse_utc_rfc3339(value: Any, *, field_name: str) -> float:
    if not isinstance(value, str) or not value.strip():
        raise AdmissionAuthorityError(f"INVALID_TIMESTAMP:{field_name}_missing_or_not_str")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise AdmissionAuthorityError(f"INVALID_TIMESTAMP:{field_name}_malformed") from exc
    if dt.tzinfo is None:
        raise AdmissionAuthorityError(f"INVALID_TIMESTAMP:{field_name}_missing_tz")
    ep = dt.timestamp()
    if not math.isfinite(ep):
        raise AdmissionAuthorityError(f"INVALID_TIMESTAMP:{field_name}_non_finite")
    return ep


def _reject_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise AdmissionAuthorityError(f"DUPLICATE_JSON_KEY:{key}")
        obj[key] = val
    return obj


def parse_strict_single_json_object(raw_text: str) -> dict[str, Any]:
    """Parse one strict JSON object, rejecting duplicate keys, markdown fences, or trailing prose."""
    if not isinstance(raw_text, str):
        raise AdmissionAuthorityError("MALFORMED_JSON:not_a_string")
    stripped = raw_text.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        raise AdmissionAuthorityError("MALFORMED_JSON:must_be_single_unwrapped_json_object")
    decoder = json.JSONDecoder(object_pairs_hook=_reject_duplicate_object_pairs)
    try:
        parsed, end_idx = decoder.raw_decode(stripped)
    except json.JSONDecodeError as exc:
        raise AdmissionAuthorityError(f"MALFORMED_JSON:{exc.msg}") from exc
    if end_idx != len(stripped):
        raise AdmissionAuthorityError("MALFORMED_JSON:trailing_content_after_json_object")
    if not isinstance(parsed, dict):
        raise AdmissionAuthorityError("MALFORMED_JSON:root_not_object")
    return parsed


def _parse_strict_json_any(raw_text: str, *, label: str) -> Any:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise AdmissionAuthorityError(f"MALFORMED_CLI_JSON:{label}_empty")
    stripped = raw_text.strip()
    decoder = json.JSONDecoder(object_pairs_hook=_reject_duplicate_object_pairs)
    try:
        parsed, end_idx = decoder.raw_decode(stripped)
    except json.JSONDecodeError as exc:
        raise AdmissionAuthorityError(f"MALFORMED_CLI_JSON:{label}:{exc.msg}") from exc
    if end_idx != len(stripped):
        raise AdmissionAuthorityError(f"MALFORMED_CLI_JSON:{label}_trailing_data")
    return parsed


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def validate_device_admission_record(
    record: dict[str, Any],
    *,
    point_of_use_utc_epoch: float,
    expected_issue_id: str,
    expected_issue_key: str,
    expected_serial: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    expected_window_id: str,
    expected_lease_id: str,
    required_operation: str,
    expected_runner_sha: str,
    expected_apk_sha256: str,
    expected_signer_sha256: str,
    expected_config_sha256: str | None = None,
    expected_workspace_id: str | None = None,
    capture_start_epoch: float | None = None,
    capture_end_epoch: float | None = None,
) -> list[str]:
    """Validate all required fields and invariants of `che11395.device_admission.v1`."""
    errors: list[str] = []

    schema = record.get("schema_version")
    if schema != DEVICE_ADMISSION_SCHEMA_V1:
        errors.append(f"ADMISSION_UNKNOWN_SCHEMA_VERSION:{schema!r}")

    state = record.get("state")
    if state == "revoked":
        errors.append("ADMISSION_STATE_REVOKED")
    elif state != "granted":
        errors.append(f"ADMISSION_STATE_NOT_GRANTED:{state!r}")

    ws_id = record.get("workspace_id")
    if not isinstance(ws_id, str) or not UUID_RE.fullmatch(ws_id):
        errors.append("ADMISSION_WORKSPACE_ID_INVALID")
    elif expected_workspace_id is not None and ws_id != expected_workspace_id:
        errors.append("ADMISSION_WORKSPACE_ID_MISMATCH")

    if record.get("issue_id") != expected_issue_id:
        errors.append("ADMISSION_ISSUE_ID_MISMATCH")
    if record.get("issue_key") != expected_issue_key:
        errors.append("ADMISSION_ISSUE_KEY_MISMATCH")

    host_val = record.get("host")
    if not isinstance(host_val, str) or host_val.strip().lower() not in ("x99", "congvc-x99"):
        errors.append(f"ADMISSION_HOST_NOT_X99:{host_val!r}")

    canon_dev = record.get("canonical_device_id")
    endpoint = record.get("endpoint")
    if not isinstance(canon_dev, str) or not canon_dev.strip():
        errors.append("ADMISSION_CANONICAL_DEVICE_ID_MISSING")
    elif canon_dev.strip() in STANDING_RESTRICTED_SERIALS:
        errors.append(f"RESTRICTED_SERIAL_FORBIDDEN:{canon_dev.strip()}")

    if not isinstance(endpoint, str) or not endpoint.strip():
        errors.append("ADMISSION_ENDPOINT_MISSING")
    elif endpoint.strip() in STANDING_RESTRICTED_SERIALS:
        errors.append(f"RESTRICTED_SERIAL_FORBIDDEN:{endpoint.strip()}")
    elif endpoint.strip() != expected_serial and (
        not isinstance(canon_dev, str) or canon_dev.strip() != expected_serial
    ):
        errors.append("ADMISSION_DEVICE_SERIAL_MISMATCH")

    if record.get("executor_agent_id") != expected_executor_agent_id:
        errors.append("ADMISSION_EXECUTOR_AGENT_ID_MISMATCH")
    if record.get("executor_run_id") != expected_executor_run_id:
        errors.append("ADMISSION_EXECUTOR_RUN_ID_MISMATCH")

    purpose = record.get("purpose")
    if not isinstance(purpose, str) or not purpose.strip():
        errors.append("ADMISSION_PURPOSE_MISSING")

    allowed_ops = record.get("allowed_operations")
    if not isinstance(allowed_ops, list) or len(allowed_ops) == 0:
        errors.append("ADMISSION_ALLOWED_OPERATIONS_EMPTY_OR_INVALID")
    else:
        seen_ops: set[str] = set()
        for op in allowed_ops:
            if not isinstance(op, str) or not op.strip():
                errors.append("ADMISSION_ALLOWED_OPERATION_NOT_STR")
                continue
            cleaned_op = op.strip()
            if "*" in cleaned_op or "?" in cleaned_op or cleaned_op.lower() == "all":
                errors.append(f"ADMISSION_WILDCARD_OPERATION_FORBIDDEN:{cleaned_op!r}")
            if cleaned_op in seen_ops:
                errors.append(f"ADMISSION_DUPLICATE_OPERATION:{cleaned_op!r}")
            seen_ops.add(cleaned_op)
        if required_operation not in seen_ops:
            errors.append(f"ADMISSION_OPERATION_NOT_ALLOWED:{required_operation!r}")

    if record.get("window_id") != expected_window_id:
        errors.append("ADMISSION_WINDOW_ID_MISMATCH")

    operator_id = record.get("operator_id")
    if not isinstance(operator_id, str) or not operator_id.strip():
        errors.append("ADMISSION_OPERATOR_ID_MISSING")

    try:
        nb_ep = _parse_utc_rfc3339(record.get("not_before"), field_name="not_before")
        exp_ep = _parse_utc_rfc3339(record.get("expires_at"), field_name="expires_at")
        if nb_ep >= exp_ep:
            errors.append("ADMISSION_WINDOW_BOUNDS_INVALID")
        if point_of_use_utc_epoch < nb_ep:
            errors.append("ADMISSION_WINDOW_NOT_YET_ACTIVE")
        if point_of_use_utc_epoch > exp_ep:
            errors.append("ADMISSION_WINDOW_EXPIRED")
        if capture_start_epoch is not None and capture_start_epoch < nb_ep:
            errors.append("ADMISSION_WINDOW_DID_NOT_COVER_CAPTURE_START")
        if capture_end_epoch is not None and capture_end_epoch > exp_ep:
            errors.append("ADMISSION_WINDOW_DID_NOT_COVER_CAPTURE_END")
    except AdmissionAuthorityError as exc:
        errors.append(str(exc))

    claim_ref = record.get("claim_reference")
    if not isinstance(claim_ref, str) or not claim_ref.strip():
        errors.append("ADMISSION_CLAIM_REFERENCE_MISSING")

    if record.get("lease_id") != expected_lease_id:
        errors.append("ADMISSION_LEASE_ID_MISMATCH")

    standing = record.get("standing_approval")
    if not isinstance(standing, dict):
        errors.append("ADMISSION_STANDING_APPROVAL_MISSING")
    else:
        standing_json = json.dumps(standing, sort_keys=True)
        if (
            STANDING_POLICY_ISSUE_KEY not in standing_json
            or STANDING_APPROVAL_DM_SOURCE_ID not in standing_json
        ):
            errors.append("ADMISSION_STANDING_APPROVAL_INVALID")

    op_rb = record.get("operator_readback")
    if not isinstance(op_rb, dict):
        errors.append("ADMISSION_OPERATOR_READBACK_MISSING")
    else:
        rb_prod = op_rb.get("producer")
        rb_ref = op_rb.get("receipt_ref")
        rb_sha = op_rb.get("sha256")
        if not isinstance(rb_prod, str) or not rb_prod.strip():
            errors.append("ADMISSION_OPERATOR_READBACK_PRODUCER_MISSING")
        if not isinstance(rb_ref, str) or not rb_ref.strip():
            errors.append("ADMISSION_OPERATOR_READBACK_RECEIPT_REF_MISSING")
        elif rb_ref.strip() in (STANDING_POLICY_ISSUE_KEY, STANDING_APPROVAL_DM_SOURCE_ID):
            errors.append("ADMISSION_OPERATOR_READBACK_POOL_REF_INSUFFICIENT")
        if not isinstance(rb_sha, str) or not SHA256_RE.fullmatch(rb_sha.strip().lower()):
            errors.append("ADMISSION_OPERATOR_READBACK_SHA256_INVALID")

    pins = record.get("pins")
    if not isinstance(pins, dict):
        errors.append("ADMISSION_PINS_MISSING")
    else:
        if (
            not isinstance(pins.get("runner_sha"), str)
            or pins["runner_sha"].strip().lower() != expected_runner_sha.strip().lower()
        ):
            errors.append("ADMISSION_RUNNER_SHA_PIN_MISMATCH")
        if (
            not isinstance(pins.get("apk_sha256"), str)
            or pins["apk_sha256"].strip().lower() != expected_apk_sha256.strip().lower()
        ):
            errors.append("ADMISSION_APK_SHA256_PIN_MISMATCH")
        if (
            not isinstance(pins.get("signer_sha256"), str)
            or pins["signer_sha256"].strip().lower() != expected_signer_sha256.strip().lower()
        ):
            errors.append("ADMISSION_SIGNER_SHA256_PIN_MISMATCH")
        if expected_config_sha256 is not None and (
            not isinstance(pins.get("config_pb_sha256"), str)
            or pins["config_pb_sha256"].strip().lower() != expected_config_sha256.strip().lower()
        ):
            errors.append("ADMISSION_CONFIG_PB_SHA256_PIN_MISMATCH")
        tc_pin = pins.get("testcase_sha256") or pins.get("case_pin")
        if not isinstance(tc_pin, str) or not tc_pin.strip():
            errors.append("ADMISSION_TESTCASE_PIN_MISSING")

    gates = record.get("gate_receipts")
    if not isinstance(gates, dict):
        errors.append("ADMISSION_GATE_RECEIPTS_MISSING")
    else:
        for req_gate in ("qualification_ref", "che387_ref", "human_final_review_ref"):
            val = gates.get(req_gate)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"ADMISSION_GATE_RECEIPT_MISSING:{req_gate}")
        ind_refs = gates.get("independent_review_refs")
        if (
            not isinstance(ind_refs, list)
            or len(ind_refs) == 0
            or any(not isinstance(x, str) or not x.strip() for x in ind_refs)
        ):
            errors.append("ADMISSION_GATE_RECEIPT_MISSING:independent_review_refs")

    return errors


def _validate_operator_window_readback_file(
    operator_window_json_path: Path | None,
    *,
    admission_record: dict[str, Any] | None,
    point_of_use_utc_epoch: float,
    expected_issue_id: str,
    expected_serial: str,
    expected_window_id: str,
    expected_lease_id: str,
) -> tuple[list[str], str | None]:
    """Verify authenticated live operator-window readback (fail closed BLOCKED when absent)."""
    if operator_window_json_path is None:
        return (
            [
                "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter:"
                "neither_device_lease_3db7d90b_nor_artemis_bed40ba4_exports_live_operator_window_state"
            ],
            None,
        )
    if operator_window_json_path.is_symlink() or not operator_window_json_path.is_file():
        return (
            ["MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter:missing_or_symlink"],
            None,
        )
    try:
        raw_bytes = operator_window_json_path.read_bytes()
    except OSError as exc:
        return ([f"OPERATOR_WINDOW_READBACK_UNREADABLE:{exc}"], None)

    actual_sha = _sha256_bytes(raw_bytes)
    errors: list[str] = []
    try:
        obj = parse_strict_single_json_object(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, AdmissionAuthorityError) as exc:
        return ([f"OPERATOR_WINDOW_READBACK_INVALID_JSON:{exc}"], actual_sha)

    if admission_record is not None:
        op_rb = admission_record.get("operator_readback")
        expected_rb_sha = op_rb.get("sha256") if isinstance(op_rb, dict) else None
        if (
            not isinstance(expected_rb_sha, str)
            or expected_rb_sha.strip().lower() != actual_sha.lower()
        ):
            errors.append("OPERATOR_WINDOW_READBACK_SHA256_MISMATCH_VS_ADMISSION")
        if obj.get("operator_id") != admission_record.get("operator_id"):
            errors.append("OPERATOR_WINDOW_OPERATOR_ID_MISMATCH")
        if obj.get("claim_reference") != admission_record.get("claim_reference"):
            errors.append("OPERATOR_WINDOW_CLAIM_REFERENCE_MISMATCH")

    try:
        obs_ep = _parse_utc_rfc3339(obj.get("observed_at_utc"), field_name="operator_observed_at")
        if obs_ep > point_of_use_utc_epoch:
            errors.append("SOURCE_OBSERVATION_IN_FUTURE:operator_window_readback")
        elif point_of_use_utc_epoch - obs_ep > AUTHORITY_MAX_FRESHNESS_SECONDS:
            errors.append("SOURCE_OBSERVATION_STALE_GT_5S:operator_window_readback")
    except AdmissionAuthorityError as exc:
        errors.append(str(exc))

    if obj.get("state") != "active" or obj.get("revoked") is not False:
        errors.append("OPERATOR_WINDOW_NOT_ACTIVE_OR_REVOKED")
    if obj.get("window_id") != expected_window_id:
        errors.append("OPERATOR_WINDOW_ID_MISMATCH")
    if obj.get("issue_id") != expected_issue_id:
        errors.append("OPERATOR_WINDOW_ISSUE_ID_MISMATCH")
    if obj.get("lease_id") != expected_lease_id:
        errors.append("OPERATOR_WINDOW_LEASE_ID_MISMATCH")
    if obj.get("endpoint") != expected_serial and obj.get("canonical_device_id") != expected_serial:
        errors.append("OPERATOR_WINDOW_DEVICE_MISMATCH")

    try:
        nb_ep = _parse_utc_rfc3339(obj.get("not_before"), field_name="operator_window_not_before")
        ex_ep = _parse_utc_rfc3339(obj.get("expires_at"), field_name="operator_window_expires_at")
        if nb_ep >= ex_ep or not (nb_ep <= point_of_use_utc_epoch <= ex_ep):
            errors.append("OPERATOR_WINDOW_OUTSIDE_ACTIVE_BOUNDS")
    except AdmissionAuthorityError as exc:
        errors.append(str(exc))

    return errors, actual_sha


def collect_and_verify_live_authority(
    *,
    issue_id: str,
    issue_key: str,
    admission_root_id: str,
    expected_admission_body_sha256: str,
    serial: str,
    executor_agent_id: str,
    executor_run_id: str,
    window_id: str,
    lease_id: str,
    required_operation: str,
    expected_runner_sha: str,
    expected_apk_sha256: str,
    expected_signer_sha256: str,
    expected_config_sha256: str | None = None,
    operator_window_json_path: Path | None = None,
    out_receipt_path: Path | None = None,
    capture_start_epoch: float | None = None,
    capture_end_epoch: float | None = None,
    multica_cli_path: str | None = None,
    device_lease_bin_path: str | None = None,
    runner_fn: CliRunnerFn | None = None,
    clock_fn: ClockPairFn | None = None,
    mode: str = "production",
) -> tuple[int, dict[str, Any]]:
    """Fetch live Sol admission root, active runs, and broker status within <= 5s and validate."""
    errors: list[str] = []
    if mode not in ("production", "fixture-self-test"):
        errors.append(f"INVALID_VALIDATION_MODE:{mode!r}")
    clock = clock_fn or _default_clock_pair
    runner = runner_fn or _default_cli_runner

    t_start_utc, t_start_mono_ns = clock()
    prev_utc, prev_mono_ns = t_start_utc, t_start_mono_ns

    def _sample_clock(step_label: str) -> tuple[float, int]:
        nonlocal prev_utc, prev_mono_ns
        cur_utc, cur_mono_ns = clock()
        if cur_mono_ns < prev_mono_ns:
            errors.append(f"CLOCK_MOVED_BACKWARD:monotonic:{step_label}")
        if cur_utc < prev_utc:
            errors.append(f"CLOCK_MOVED_BACKWARD:utc:{step_label}")
        prev_utc, prev_mono_ns = cur_utc, cur_mono_ns
        return cur_utc, cur_mono_ns

    if not UUID_RE.fullmatch(issue_id.strip()):
        errors.append("INVALID_ISSUE_ID")
    if not UUID_RE.fullmatch(admission_root_id.strip()):
        errors.append("INVALID_ADMISSION_ROOT_ID")
    if not SHA256_RE.fullmatch(expected_admission_body_sha256.strip().lower()):
        errors.append("INVALID_EXPECTED_ADMISSION_BODY_SHA256")
    if serial.strip() in STANDING_RESTRICTED_SERIALS:
        errors.append(f"RESTRICTED_SERIAL_FORBIDDEN:{serial.strip()}")

    effective_multica_cli = (
        multica_cli_path
        if multica_cli_path is not None
        else os.environ.get("MULTICA_CLI_PATH", "").strip()
    )
    effective_lease_bin = (
        device_lease_bin_path if device_lease_bin_path is not None else DEFAULT_DEVICE_LEASE_BIN
    )

    if not effective_multica_cli or (
        runner_fn is None and not Path(effective_multica_cli).is_file()
    ):
        errors.append("MULTICA_CLI_UNAVAILABLE:missing_task_injected_MULTICA_CLI_PATH")
    if not effective_lease_bin or (runner_fn is None and not Path(effective_lease_bin).is_file()):
        errors.append("DEVICE_LEASE_CLI_UNAVAILABLE:missing_device_lease_binary")

    command_receipts: list[dict[str, Any]] = []
    multica_version_str = "unavailable"
    comments_raw: Any = None
    runs_raw: Any = None
    runs_observed_epoch: float | None = None
    lease_raw: Any = None

    def _exec_step(step_name: str, argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        s_utc, s_mono = _sample_clock(f"{step_name}_start")
        try:
            proc = runner(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            e_utc, e_mono = _sample_clock(f"{step_name}_exc")
            errors.append(f"CLI_EXECUTION_FAILED:{step_name}:{exc}")
            command_receipts.append(
                {
                    "step": step_name,
                    "exact_argv": argv,
                    "request_started_at_utc": _epoch_to_utc_iso(s_utc),
                    "request_completed_at_utc": _epoch_to_utc_iso(e_utc),
                    "request_started_monotonic_ns": s_mono,
                    "request_completed_monotonic_ns": e_mono,
                    "duration_ms": round((e_mono - s_mono) / 1_000_000.0, 3),
                    "exit_code": None,
                    "raw_stdout_sha256": None,
                    "raw_stderr_sha256": None,
                }
            )
            return None
        e_utc, e_mono = _sample_clock(f"{step_name}_end")
        command_receipts.append(
            {
                "step": step_name,
                "exact_argv": argv,
                "request_started_at_utc": _epoch_to_utc_iso(s_utc),
                "request_completed_at_utc": _epoch_to_utc_iso(e_utc),
                "request_started_monotonic_ns": s_mono,
                "request_completed_monotonic_ns": e_mono,
                "duration_ms": round((e_mono - s_mono) / 1_000_000.0, 3),
                "exit_code": proc.returncode,
                "raw_stdout_sha256": _sha256_str(proc.stdout or ""),
                "raw_stderr_sha256": _sha256_str(proc.stderr or ""),
            }
        )
        return proc

    if not errors:
        ver_proc = _exec_step("multica_version", [effective_multica_cli, "--version"])
        if ver_proc is not None and ver_proc.returncode == 0:
            first_line = (ver_proc.stdout or "").strip().splitlines()
            if first_line:
                multica_version_str = first_line[0].strip()

        c_proc = _exec_step(
            "multica_admission_thread",
            [
                effective_multica_cli,
                "issue",
                "comment",
                "list",
                issue_id.strip(),
                "--thread",
                admission_root_id.strip(),
                "--tail",
                "1",
                "--output",
                "json",
            ],
        )
        if c_proc is None or c_proc.returncode != 0:
            errors.append(
                f"MULTICA_COMMENT_LIST_FAILED:{c_proc.returncode if c_proc is not None else 'exc'}"
            )
        else:
            try:
                comments_raw = _parse_strict_json_any(c_proc.stdout, label="comment_list")
            except AdmissionAuthorityError as exc:
                errors.append(str(exc))

        r_proc = _exec_step(
            "multica_active_runs",
            [
                effective_multica_cli,
                "issue",
                "runs",
                issue_id.strip(),
                "--active",
                "--output",
                "json",
            ],
        )
        if r_proc is None or r_proc.returncode != 0:
            errors.append(
                f"MULTICA_ACTIVE_RUNS_FAILED:{r_proc.returncode if r_proc is not None else 'exc'}"
            )
        else:
            try:
                runs_raw = _parse_strict_json_any(r_proc.stdout, label="active_runs")
            except AdmissionAuthorityError as exc:
                errors.append(str(exc))
            m_obs = OBSERVED_AT_STDERR_RE.search(r_proc.stderr or "")
            if m_obs:
                try:
                    runs_observed_epoch = _parse_utc_rfc3339(
                        m_obs.group(1), field_name="multica_runs_observed_at"
                    )
                except AdmissionAuthorityError as exc:
                    errors.append(str(exc))

        l_proc = _exec_step(
            "dlp1_lease_status",
            [
                effective_lease_bin,
                "status",
                "--lease-id",
                lease_id.strip(),
                "--principal",
                executor_agent_id.strip(),
                "--run-id",
                executor_run_id.strip(),
            ],
        )
        if l_proc is None or l_proc.returncode != 0:
            errors.append(
                f"DLP1_LEASE_STATUS_FAILED:{l_proc.returncode if l_proc is not None else 'exc'}"
            )
        else:
            try:
                lease_raw = _parse_strict_json_any(l_proc.stdout, label="lease_status")
            except AdmissionAuthorityError as exc:
                errors.append(str(exc))

    t_end_utc, t_end_mono_ns = _sample_clock("point_of_use")
    collection_mono_s = (t_end_mono_ns - t_start_mono_ns) / 1_000_000_000.0
    collection_utc_s = t_end_utc - t_start_utc
    if (
        collection_mono_s > AUTHORITY_MAX_FRESHNESS_SECONDS
        or collection_utc_s > AUTHORITY_MAX_FRESHNESS_SECONDS
    ):
        errors.append(
            f"AUTHORITY_COLLECTION_EXCEEDED_5S:mono={collection_mono_s:.3f}s,utc={collection_utc_s:.3f}s"
        )

    if runs_observed_epoch is not None:
        if runs_observed_epoch > t_end_utc:
            errors.append("SOURCE_OBSERVATION_IN_FUTURE:multica_active_runs")
        elif t_end_utc - runs_observed_epoch > AUTHORITY_MAX_FRESHNESS_SECONDS:
            errors.append("SOURCE_OBSERVATION_STALE_GT_5S:multica_active_runs")
    elif runs_raw is not None:
        errors.append("MULTICA_ACTIVE_RUNS_MISSING_OBSERVED_AT_TIMESTAMP")

    # Validate active executor run
    matched_workspace_id: str | None = None
    if isinstance(runs_raw, list):
        matched_runs = [
            r
            for r in runs_raw
            if isinstance(r, dict)
            and r.get("id") == executor_run_id.strip()
            and r.get("issue_id") == issue_id.strip()
            and r.get("agent_id") == executor_agent_id.strip()
            and r.get("status") == "running"
            and r.get("completed_at") is None
        ]
        if len(matched_runs) != 1:
            errors.append("ACTIVE_RUN_MISSING_OR_MISMATCH")
        else:
            ws = matched_runs[0].get("workspace_id")
            if isinstance(ws, str) and UUID_RE.fullmatch(ws):
                matched_workspace_id = ws
    elif runs_raw is not None:
        errors.append("ACTIVE_RUNS_PAYLOAD_NOT_LIST")

    # Validate live DLP-1 broker `status` (while noting `grants[]` limitation!)
    if isinstance(lease_raw, dict):
        if lease_raw.get("state") != "active":
            errors.append(f"LEASE_STATE_MISSING_OR_NOT_ACTIVE:{lease_raw.get('state')!r}")
        if lease_raw.get("access_phase") != "work":
            errors.append(
                f"LEASE_ACCESS_PHASE_MISSING_OR_NOT_WORK:{lease_raw.get('access_phase')!r}"
            )
        if lease_raw.get("lease_id") != lease_id.strip():
            errors.append("LEASE_ID_MISMATCH")
        if lease_raw.get("holder") != executor_agent_id.strip():
            errors.append("LEASE_HOLDER_MISMATCH")
        if lease_raw.get("run_id") != executor_run_id.strip():
            errors.append("LEASE_RUN_ID_MISMATCH")
        exp_at = lease_raw.get("expires_at")
        st_at = lease_raw.get("started_at")
        if type(exp_at) not in (int, float) or float(exp_at) <= t_end_utc:
            errors.append("LEASE_EXPIRED_AT_POINT_OF_USE")
        elif capture_end_epoch is not None and float(exp_at) < capture_end_epoch:
            errors.append("LEASE_EXPIRED_BEFORE_CAPTURE_END")
        if type(st_at) not in (int, float) or float(st_at) > t_end_utc:
            errors.append("LEASE_STARTED_IN_FUTURE")
        elif capture_start_epoch is not None and float(st_at) > capture_start_epoch:
            errors.append("LEASE_STARTED_AFTER_CAPTURE_START")
        binding = lease_raw.get("binding")
        if (
            not isinstance(binding, dict)
            or binding.get("issue_id") != issue_id.strip()
            or binding.get("agent_id") != executor_agent_id.strip()
            or binding.get("run_id") != executor_run_id.strip()
        ):
            errors.append("LEASE_BINDING_MISMATCH")
        devs = lease_raw.get("devices")
        if not isinstance(devs, list) or len(devs) != 1 or not isinstance(devs[0], dict):
            errors.append("LEASE_DEVICES_UNAMBIGUOUS_SINGLE_DEVICE_REQUIRED")
        else:
            d0 = devs[0]
            if d0.get("restricted") is not False:
                errors.append("LEASE_DEVICE_RESTRICTED")
            if d0.get("endpoint") != serial.strip() and d0.get("device_id") != serial.strip():
                errors.append("LEASE_DEVICE_ENDPOINT_MISMATCH")
    elif lease_raw is not None:
        errors.append("LEASE_STATUS_PAYLOAD_NOT_OBJECT")

    # Validate dedicated Sol admission root comment + strict single JSON body
    admission_record: dict[str, Any] | None = None
    comment_meta: dict[str, Any] | None = None
    if isinstance(comments_raw, list):
        if len(comments_raw) == 0:
            errors.append("ADMISSION_ROOT_MISSING_OR_DELETED")
        else:
            if len(comments_raw) > 1 or any(
                isinstance(item, dict) and item.get("parent_id") is not None
                for item in comments_raw
            ):
                errors.append("ADMISSION_THREAD_CLOSED_BY_REPLY")
            root = comments_raw[0]
            if not isinstance(root, dict):
                errors.append("ADMISSION_ROOT_NOT_OBJECT")
            else:
                if root.get("reply_count") not in (None, 0):
                    errors.append("ADMISSION_THREAD_CLOSED_BY_REPLY")
                if root.get("id") != admission_root_id.strip():
                    errors.append("ADMISSION_ROOT_ID_MISMATCH")
                if root.get("issue_id") is not None and root.get("issue_id") != issue_id.strip():
                    errors.append("ADMISSION_COMMENT_ISSUE_ID_MISMATCH")
                if root.get("parent_id") is not None:
                    errors.append("ADMISSION_NOT_THREAD_ROOT")
                if (
                    root.get("type") != "comment"
                    or root.get("deleted") is True
                    or root.get("deleted_at") is not None
                ):
                    errors.append("ADMISSION_RECORD_DELETED")
                if root.get("author_type") != "agent" or root.get("author_id") != SOL_AGENT_ID:
                    errors.append("ADMISSION_AUTHOR_NOT_SOL")
                rev = root.get("revision")
                if type(rev) is not int or rev != 1:
                    errors.append(f"ADMISSION_REVISION_NOT_ONE:{rev!r}")

                content_str = root.get("content")
                if not isinstance(content_str, str):
                    errors.append("ADMISSION_CONTENT_MISSING")
                else:
                    actual_body_sha = _sha256_str(content_str)
                    if actual_body_sha != expected_admission_body_sha256.strip().lower():
                        errors.append("ADMISSION_BODY_SHA256_MISMATCH")
                    try:
                        admission_record = parse_strict_single_json_object(content_str)
                    except AdmissionAuthorityError as exc:
                        errors.append(str(exc))

                comment_meta = {
                    "id": root.get("id"),
                    "author_type": root.get("author_type"),
                    "author_id": root.get("author_id"),
                    "revision": rev,
                    "created_at": root.get("created_at"),
                    "updated_at": root.get("updated_at"),
                    "reply_count": len(comments_raw) - 1,
                }
    elif comments_raw is not None:
        errors.append("ADMISSION_COMMENTS_PAYLOAD_NOT_LIST")

    if admission_record is not None:
        errors.extend(
            validate_device_admission_record(
                admission_record,
                point_of_use_utc_epoch=t_end_utc,
                expected_issue_id=issue_id.strip(),
                expected_issue_key=issue_key.strip(),
                expected_serial=serial.strip(),
                expected_executor_agent_id=executor_agent_id.strip(),
                expected_executor_run_id=executor_run_id.strip(),
                expected_window_id=window_id.strip(),
                expected_lease_id=lease_id.strip(),
                required_operation=required_operation,
                expected_runner_sha=expected_runner_sha,
                expected_apk_sha256=expected_apk_sha256,
                expected_signer_sha256=expected_signer_sha256,
                expected_config_sha256=expected_config_sha256,
                expected_workspace_id=matched_workspace_id,
                capture_start_epoch=capture_start_epoch,
                capture_end_epoch=capture_end_epoch,
            )
        )

    op_window_sha: str | None = None
    if mode == "production":
        errors.append(
            "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter:"
            "neither_device_lease_3db7d90b_nor_artemis_bed40ba4_exports_live_operator_window_state"
        )
        if operator_window_json_path is not None:
            errors.append("SUPPLIED_OPERATOR_WINDOW_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION")
    else:
        op_errs, op_window_sha = _validate_operator_window_readback_file(
            operator_window_json_path,
            admission_record=admission_record,
            point_of_use_utc_epoch=t_end_utc,
            expected_issue_id=issue_id.strip(),
            expected_serial=serial.strip(),
            expected_window_id=window_id.strip(),
            expected_lease_id=lease_id.strip(),
        )
        errors.extend(op_errs)

    is_valid = len(errors) == 0
    receipt: dict[str, Any] = {
        "schema_version": LIVE_AUTHORITY_RECEIPT_SCHEMA_V1,
        "verdict": "VALID" if is_valid else "BLOCKED",
        "validation_mode": mode,
        "traceable_receipt_only_not_self_authorizing": True,
        "broker_grants_limitation_noted": True,
        "broker_grants_limitation": (
            "dlp1_broker_3db7d90b_returns_committed_acquisition_time_grants_only;"
            "status_and_inventory_do_not_prove_unrevoked_issue_window_without_operator_readback"
        ),
        "required_operation": required_operation,
        "issue_id": issue_id.strip(),
        "issue_key": issue_key.strip(),
        "admission_root_id": admission_root_id.strip(),
        "expected_admission_body_sha256": expected_admission_body_sha256.strip().lower(),
        "serial": serial.strip(),
        "executor_agent_id": executor_agent_id.strip(),
        "executor_run_id": executor_run_id.strip(),
        "window_id": window_id.strip(),
        "lease_id": lease_id.strip(),
        "freshness_bound_seconds": AUTHORITY_MAX_FRESHNESS_SECONDS,
        "request_started_at_utc": _epoch_to_utc_iso(t_start_utc),
        "request_completed_at_utc": _epoch_to_utc_iso(t_end_utc),
        "request_started_monotonic_ns": t_start_mono_ns,
        "request_completed_monotonic_ns": t_end_mono_ns,
        "collection_duration_seconds": round(collection_mono_s, 6),
        "producers": {
            "multica_cli_version": multica_version_str,
            "dlp1_broker_source_pin": "3db7d90b78ddca84de5b2f043f96d278e1289ef4",
            "operator_window_readback_sha256": op_window_sha,
        },
        "commands": command_receipts,
        "authenticated_comment_envelope": comment_meta,
        "errors": errors,
    }
    receipt["receipt_sha256"] = _sha256_bytes(
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )

    if out_receipt_path is not None:
        _atomic_write_private_json(out_receipt_path, receipt)

    return (0 if is_valid else 2), receipt


def verify_runner_per_operation_authority_checks(
    *,
    export_manifest: dict[str, Any] | None,
    expected_admission_root_id: str,
    expected_admission_body_sha256: str,
    expected_lease_id: str,
    expected_executor_run_id: str,
    post_export_authority_receipt: dict[str, Any],
    mode: str = "production",
) -> list[str]:
    """Verify runner per-operation structured authority hook checks + post-export re-fetch.

    Because `cheese-work/artemis` (`bed40ba4` and PR #363 `f2a150e6`) currently only calls
    `DeviceExecutionLock.validate_handoff()` without re-fetching `che11395.device_admission.v1`
    before each device operation, `VERIFIED_RUNNER_AUTHORITY_HOOK_SHAS` is empty. In default
    `mode == "production"`, production stays unconditionally `BLOCKED` and any caller-supplied
    `structured_authority_checks` on an unverified runner SHA are rejected as
    `UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES`.
    """
    errors: list[str] = []
    if mode not in ("production", "fixture-self-test"):
        return [f"INVALID_VALIDATION_MODE:{mode!r}"]
    if not isinstance(export_manifest, dict):
        return ["MISSING_PRODUCER_BLOCKED:perfetto_startup_trace_manifest"]

    pins = export_manifest.get("pins")
    runner_sha = (
        pins.get("runner_sha", "").strip().lower()
        if isinstance(pins, dict) and isinstance(pins.get("runner_sha"), str)
        else ""
    )
    runner_is_verified_hook_producer = runner_sha in VERIFIED_RUNNER_AUTHORITY_HOOK_SHAS

    checks = export_manifest.get("structured_authority_checks")
    if mode == "production" and not runner_is_verified_hook_producer:
        errors.append(
            "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook:"
            "no_independently_verified_runner_producer_exists"
        )
        if checks is not None:
            errors.append(
                "UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES:"
                "unverified_runner_producer_cannot_self_attest_per_op_checks"
            )

    if not isinstance(checks, list) or len(checks) == 0:
        if not errors:
            errors.append(
                "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook:"
                "artemis_perfetto_startup_lacks_per_operation_che11395_device_admission_v1_checks"
            )
        return errors

    lifecycle = export_manifest.get("lifecycle")
    cap_start_ep: float | None = None
    cap_export_ep: float | None = None
    if isinstance(lifecycle, dict):
        try:
            cap_start_ep = _parse_utc_rfc3339(
                lifecycle.get("capture_started_at_utc"), field_name="capture_started_at_utc"
            )
            cap_export_ep = _parse_utc_rfc3339(
                lifecycle.get("exported_at_utc"), field_name="exported_at_utc"
            )
        except AdmissionAuthorityError as exc:
            errors.append(str(exc))

    observed_stages: list[str] = []
    prev_ep: float | None = None
    for idx, item in enumerate(checks):
        if not isinstance(item, dict):
            errors.append(f"RUNNER_AUTHORITY_HOOK_INVALID:entry_{idx}_not_object")
            continue
        stage = item.get("operation")
        if not isinstance(stage, str) or not stage.strip():
            errors.append(f"RUNNER_AUTHORITY_HOOK_INVALID:entry_{idx}_missing_operation")
        else:
            observed_stages.append(stage.strip())
        if item.get("verified") is not True:
            errors.append(
                f"MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS:stage_{stage}_not_verified"
            )
        if item.get("admission_root_id") != expected_admission_root_id.strip():
            errors.append(f"RUNNER_AUTHORITY_HOOK_ROOT_MISMATCH:stage_{stage}")
        if (
            not isinstance(item.get("admission_body_sha256"), str)
            or item["admission_body_sha256"].strip().lower()
            != expected_admission_body_sha256.strip().lower()
        ):
            errors.append(f"RUNNER_AUTHORITY_HOOK_BODY_SHA256_MISMATCH:stage_{stage}")
        if item.get("admission_revision") != 1 or item.get("admission_state") != "granted":
            errors.append(
                f"MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS:stage_{stage}_rev_or_state"
            )
        if item.get("reply_count") != 0:
            errors.append(f"MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS:stage_{stage}_reply")
        if (
            item.get("lease_id") != expected_lease_id.strip()
            or item.get("lease_state") != "active"
            or item.get("lease_access_phase") != "work"
        ):
            errors.append(f"RUNNER_AUTHORITY_HOOK_LEASE_INVALID:stage_{stage}")
        if item.get("executor_run_id") != expected_executor_run_id.strip():
            errors.append(f"RUNNER_AUTHORITY_HOOK_RUN_ID_MISMATCH:stage_{stage}")
        dur_ms = item.get("collection_duration_ms")
        if (
            type(dur_ms) not in (int, float)
            or float(dur_ms) < 0.0
            or float(dur_ms) > AUTHORITY_MAX_FRESHNESS_SECONDS * 1000.0
        ):
            errors.append(f"RUNNER_AUTHORITY_HOOK_STALE_GT_5S:stage_{stage}")
        try:
            c_ep = _parse_utc_rfc3339(item.get("checked_at_utc"), field_name=f"stage_{idx}_checked")
            if prev_ep is not None and c_ep < prev_ep:
                errors.append("RUNNER_AUTHORITY_HOOK_NON_MONOTONIC_TIMESTAMPS")
            prev_ep = c_ep
            if (
                cap_start_ep is not None
                and cap_export_ep is not None
                and not (
                    cap_start_ep - AUTHORITY_MAX_FRESHNESS_SECONDS
                    <= c_ep
                    <= cap_export_ep + AUTHORITY_MAX_FRESHNESS_SECONDS
                )
            ):
                errors.append(
                    f"RUNNER_AUTHORITY_HOOK_TIMESTAMP_OUTSIDE_CAPTURE_BOUNDS:stage_{stage}"
                )
        except AdmissionAuthorityError as exc:
            errors.append(str(exc))

    for req_stage in REQUIRED_RUNNER_AUTHORITY_STAGES:
        if req_stage not in observed_stages:
            errors.append(f"RUNNER_AUTHORITY_HOOK_MISSING_STAGE:{req_stage}")

    if post_export_authority_receipt.get("verdict") != "VALID":
        errors.append(
            "MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS:post_export_live_authority_refetch_failed"
        )

    return errors
