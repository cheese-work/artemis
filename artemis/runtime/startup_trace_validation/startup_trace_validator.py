#!/usr/bin/env python3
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

"""Fail-closed Perfetto startup trace export, producer, freshness, authority, and pin validator (v2).

Remediates Sonnet findings F1-F7 (CHE-11805):
- F1: Enforces config .pb, SQL template, and trace_processor_shell SHA-256 pins BEFORE execution.
- F2: Enforces mandatory positive lease `state` and `access_phase`, `max_age` freshness against
      an observed clock, exact issue/serial/executor/window/lease bindings, and structured
      admission/revocation authority (`artemis.android_device_authority.v1`) with zero prose regex.
- F3: Consumes genuine producer schemas (`CHE-11780` `artemis.perfetto_startup_trace.v1`,
      `CHE-11783` `artemis.apk_identity.v1` + `artemis.device_diagnostics.v1`, DLP-1
      `device-lease status`/`inventory`, and `multica issue runs --active --output json`);
      missing producers fail closed as `BLOCKED` without hand-made JSON.
- F4/F5: Consumes PerfettoSQL v2 positive cold-start proof, Flutter first-frame attribution,
      and disjoint exclusive self-time attribution.
- F7: Enforces privacy-safe TraceConfig wire verification and emits zero raw log messages.
"""

from __future__ import annotations

from datetime import datetime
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

try:
    from artemis.runtime.startup_trace_validation.startup_trace_authority import (
        CliRunnerFn,
        ClockPairFn,
        collect_and_verify_live_authority,
        verify_runner_per_operation_authority_checks,
    )
    from artemis.runtime.startup_trace_validation.startup_trace_config import (
        TraceConfigError,
        build_trace_config_bytes_and_text,
        validate_component,
        validate_package,
        validate_serial,
        verify_trace_config_pb_bytes,
    )
    from artemis.runtime.startup_trace_validation.startup_trace_parser import (
        parse_perfetto_csv_output,
        render_perfetto_sql,
        validate_ui_framework,
    )
except ModuleNotFoundError:
    from startup_trace_authority import (
        CliRunnerFn,
        ClockPairFn,
        collect_and_verify_live_authority,
        verify_runner_per_operation_authority_checks,
    )
    from startup_trace_config import (
        TraceConfigError,
        build_trace_config_bytes_and_text,
        validate_component,
        validate_package,
        validate_serial,
        verify_trace_config_pb_bytes,
    )
    from startup_trace_parser import (
        parse_perfetto_csv_output,
        render_perfetto_sql,
        validate_ui_framework,
    )

VALIDATION_SCHEMA_VERSION = "che11395.startup_trace_validation.v2"
ARTEMIS_MANIFEST_SCHEMA_V1 = "artemis.perfetto_startup_trace.v1"
CHE11783_APK_IDENTITY_SCHEMA_V1 = "artemis.apk_identity.v1"
CHE11783_DEVICE_DIAGNOSTICS_SCHEMA_V1 = "artemis.device_diagnostics.v1"
STRUCTURED_AUTHORITY_SCHEMA_V1 = "artemis.android_device_authority.v1"
PROVENANCE_SCHEMA_V1 = "artemis.trace_processor_provenance.v1"

PINNED_TRACE_PROCESSOR_SHA256 = "2434129a3af4dc9e2034a476f7b76447b490975213e301769310d3bd0d5d6458"
PINNED_TRACE_PROCESSOR_SIZE_BYTES = 15885448
PINNED_SQL_TEMPLATE_SHA256 = "25d4124f02193974b9688d5510d84ba1c44d7acc9ab996079d9b369e17cee503"
PINNED_PROVENANCE_JSON_SHA256 = "0e2585c6871cacbafbd1ea79103c20fec56ad0be847cece4ba811837f8821e9a"

DEFAULT_MAX_AGE_SECONDS = 300.0
MIN_MAX_AGE_SECONDS = 1.0
MAX_MAX_AGE_SECONDS = 3600.0
MAX_CLOCK_SKEW_SECONDS = 5.0

STANDING_RESTRICTED_SERIALS = frozenset({"500c592"})
SOL_AGENT_ID = "5cd75ce5-d323-4004-9779-7e2ccf16bde4"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

AM_ERROR_LINE_RE = re.compile(r"^\s*(Error\b|Exception occurred\b|SecurityException\b)")
AM_NOT_STARTED_RE = re.compile(r"^\s*Warning:\s*Activity not started\b")
AM_STATUS_RE = re.compile(r"^\s*Status:\s*(.+?)\s*$")
AM_LAUNCH_STATE_RE = re.compile(r"^\s*LaunchState:\s*(.+?)\s*$")
AM_TOTAL_TIME_STRICT_RE = re.compile(r"^\s*TotalTime:\s*([0-9]+)\s*$")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    data = path.read_bytes()
    return _sha256_bytes(data), len(data)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return _sha256_bytes(encoded)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _parse_iso_utc_to_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


def _is_fresh_epoch(
    sample_epoch: float | None,
    *,
    observed_now_epoch: float,
    max_age_seconds: float,
) -> bool:
    if sample_epoch is None or not math.isfinite(sample_epoch):
        return False
    age = observed_now_epoch - sample_epoch
    return -MAX_CLOCK_SKEW_SECONDS <= age <= max_age_seconds


def _parse_am_start_cold_total_time(
    stdout: str, stderr: str, exit_code: Any
) -> tuple[int | None, str | None]:
    if type(exit_code) is not int or exit_code != 0:
        return None, f"nonzero_exit:{exit_code!r}"
    for line in stdout.splitlines() + stderr.splitlines():
        if AM_ERROR_LINE_RE.match(line):
            return None, "launch_error"
        if AM_NOT_STARTED_RE.match(line):
            return None, "activity_not_started"
    totals: list[int] = []
    saw_cold = False
    for line in stdout.splitlines():
        m_st = AM_STATUS_RE.match(line)
        if m_st and m_st.group(1).strip().lower() != "ok":
            return None, f"non_ok_status:{m_st.group(1).strip()}"
        m_ls = AM_LAUNCH_STATE_RE.match(line)
        if m_ls:
            if m_ls.group(1).strip().lower() != "cold":
                return None, f"non_cold_launch_state:{m_ls.group(1).strip()}"
            saw_cold = True
        if "totaltime" in line.lower():
            m_tt = AM_TOTAL_TIME_STRICT_RE.match(line)
            if m_tt is None:
                return None, "malformed_total_time"
            val = int(m_tt.group(1))
            if val <= 0:
                return None, "non_positive_total_time"
            totals.append(val)
    if not totals:
        return None, "missing_total_time"
    if len(totals) > 1:
        return None, "duplicate_total_time"
    if not saw_cold:
        return None, "missing_cold_launch_state"
    return totals[0], None


def _load_json_with_mtime(path: Path, label: str) -> tuple[Any, str, float | None, str | None]:
    if path.is_symlink() or not path.is_file():
        return None, "", None, f"MISSING_PRODUCER_BLOCKED:{label}:{path}"
    try:
        st = path.stat()
        raw = path.read_bytes()
    except OSError as exc:
        return None, "", None, f"UNREADABLE_INPUT_FILE:{label}:{exc}"
    sha = _sha256_bytes(raw)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, sha, st.st_mtime, f"MALFORMED_JSON:{label}:{exc}"
    return obj, sha, st.st_mtime, None


def _has_synthetic_marker(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("synthetic") is True or obj.get("selftest_mode") is True:
        return True
    origin = obj.get("evidence_origin")
    if origin is not None and origin != "admitted_physical_device":
        return True
    return False


def verify_trace_processor_binary(
    tp_bin: Path,
    *,
    provenance_path: Path | None = None,
) -> tuple[list[str], str]:
    """Fail-closed SHA-256, size, hardlink, symlink, and provenance verification for F1."""
    errors: list[str] = []
    actual_tp_sha = ""

    if provenance_path is not None:
        if provenance_path.is_symlink() or not provenance_path.is_file():
            errors.append("MISSING_OR_SYMLINK_TRACE_PROCESSOR_PROVENANCE")
        else:
            prov_sha, _ = _sha256_file(provenance_path)
            if prov_sha != PINNED_PROVENANCE_JSON_SHA256:
                errors.append(f"UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PROVENANCE_PIN:{prov_sha}")
            else:
                try:
                    prov_obj = json.loads(provenance_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    errors.append("MALFORMED_TRACE_PROCESSOR_PROVENANCE_JSON")
                else:
                    if (
                        not isinstance(prov_obj, dict)
                        or prov_obj.get("schema_version") != PROVENANCE_SCHEMA_V1
                        or prov_obj.get("sha256") != PINNED_TRACE_PROCESSOR_SHA256
                        or prov_obj.get("size_bytes") != PINNED_TRACE_PROCESSOR_SIZE_BYTES
                    ):
                        errors.append("INVALID_TRACE_PROCESSOR_PROVENANCE_CONTRACT")

    if tp_bin.is_symlink():
        errors.append("UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN:symlink_forbidden")
        return errors, actual_tp_sha
    if not tp_bin.is_file():
        errors.append(
            "MISSING_PRODUCER_BLOCKED:trace_processor_shell:"
            "run_fetch_trace_processor_or_use_v2_archive"
        )
        return errors, actual_tp_sha

    try:
        st = os.stat(tp_bin)
        actual_tp_sha, actual_size = _sha256_file(tp_bin)
    except OSError as exc:
        errors.append(f"UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN:stat_error:{exc}")
        return errors, actual_tp_sha

    if st.st_nlink != 1:
        errors.append(f"UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN:multi_hardlink:{st.st_nlink}")
    if actual_size != PINNED_TRACE_PROCESSOR_SIZE_BYTES:
        errors.append(
            f"UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN:size_mismatch:{actual_size}!={PINNED_TRACE_PROCESSOR_SIZE_BYTES}"
        )
    if actual_tp_sha != PINNED_TRACE_PROCESSOR_SHA256:
        errors.append(
            f"UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN:sha256_mismatch:{actual_tp_sha}!={PINNED_TRACE_PROCESSOR_SHA256}"
        )
    return errors, actual_tp_sha


def verify_pinned_tools_and_config(
    *,
    package_root: Path,
    config_pb_path: Path,
    expected_package: str,
    expected_config_sha256: str | None = None,
    trace_processor_bin: Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Enforce config .pb, SQL template, provenance, and trace_processor_shell pins BEFORE execution (F1, F7)."""
    errors: list[str] = []
    hashes: dict[str, str] = {}

    # 1. Verify TraceConfig .pb pin and privacy/DISCARD wire policy
    if config_pb_path.is_symlink() or not config_pb_path.is_file():
        errors.append(f"MISSING_CONFIG_PB_FILE:{config_pb_path}")
    else:
        cfg_bytes = config_pb_path.read_bytes()
        if not cfg_bytes:
            errors.append("EMPTY_CONFIG_PB_FILE")
        else:
            actual_cfg_sha = _sha256_bytes(cfg_bytes)
            hashes["config_pb_sha256"] = actual_cfg_sha
            try:
                default_pb, _, _ = build_trace_config_bytes_and_text(package=expected_package)
                default_cfg_sha = _sha256_bytes(default_pb)
            except TraceConfigError as exc:
                errors.append(f"INVALID_TARGET_IDENTIFIER:{exc}")
                default_cfg_sha = ""

            effective_pin = (
                expected_config_sha256.strip().lower()
                if expected_config_sha256 is not None
                else default_cfg_sha
            )
            if not effective_pin or not SHA256_RE.fullmatch(effective_pin):
                errors.append("INVALID_EXPECTED_CONFIG_SHA256")
            elif actual_cfg_sha != effective_pin:
                errors.append(
                    f"UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN:{actual_cfg_sha}!={effective_pin}"
                )

            try:
                verify_trace_config_pb_bytes(cfg_bytes, expected_package=expected_package)
            except TraceConfigError as exc:
                errors.append(f"UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN:wire_policy:{exc}")

    # 2. Verify SQL template v2 pin
    sql_tmpl = package_root / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl"
    if sql_tmpl.is_symlink() or not sql_tmpl.is_file():
        errors.append("MISSING_SQL_TEMPLATE")
    else:
        tmpl_sha, _ = _sha256_file(sql_tmpl)
        hashes["template_sql_sha256"] = tmpl_sha
        if tmpl_sha != PINNED_SQL_TEMPLATE_SHA256:
            errors.append(
                f"UNTRUSTED_OR_MODIFIED_SQL_TEMPLATE_PIN:{tmpl_sha}!={PINNED_SQL_TEMPLATE_SHA256}"
            )

    # 3. Verify trace_processor_shell provenance and binary pin
    prov_path = package_root / "TRACE_PROCESSOR_PROVENANCE.json"
    effective_tp = (
        trace_processor_bin
        if trace_processor_bin is not None
        else (package_root / "trace_processor_shell")
    )
    tp_errs, tp_sha = verify_trace_processor_binary(effective_tp, provenance_path=prov_path)
    if tp_sha:
        hashes["trace_processor_shell_sha256"] = tp_sha
    if prov_path.is_file() and not prov_path.is_symlink():
        hashes["trace_processor_provenance_sha256"] = _sha256_file(prov_path)[0]
    errors.extend(tp_errs)

    return errors, hashes


def validate_dlp1_lease_snapshot(
    raw_lease_obj: Any,
    *,
    snapshot_mtime: float | None,
    observed_now_epoch: float,
    max_age_seconds: float,
    expected_issue_id: str,
    expected_issue_key: str,
    expected_serial: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    expected_window_id: str,
    capture_start_epoch: float | None,
    capture_end_epoch: float | None,
    inventory_obj: Any = None,
    inventory_mtime: float | None = None,
) -> list[str]:
    """Validate genuine DLP-1 `device-lease status` (and optional `inventory`) JSON for F2/F3."""
    errors: list[str] = []
    if not isinstance(raw_lease_obj, dict):
        return ["MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:not_json_object"]

    if raw_lease_obj.get("producer") == "dlp1.device_lease_status.v1" and isinstance(
        raw_lease_obj.get("status"), dict
    ):
        obs_ep = _parse_iso_utc_to_epoch(raw_lease_obj.get("observed_at_utc"))
        if not _is_fresh_epoch(
            obs_ep,
            observed_now_epoch=observed_now_epoch,
            max_age_seconds=max_age_seconds,
        ):
            errors.append("STALE_LEASE_SNAPSHOT_EXCEEDS_MAX_AGE:observed_at_utc")
        lease_obj = raw_lease_obj["status"]
    else:
        lease_obj = raw_lease_obj

    if not _is_fresh_epoch(
        snapshot_mtime,
        observed_now_epoch=observed_now_epoch,
        max_age_seconds=max_age_seconds,
    ):
        errors.append("STALE_LEASE_SNAPSHOT_EXCEEDS_MAX_AGE:file_mtime")

    # F2: Positive authoritative `state` and `access_phase` are MANDATORY (never fail-open when absent)
    if "state" not in lease_obj or lease_obj.get("state") != "active":
        errors.append(f"LEASE_STATE_MISSING_OR_NOT_ACTIVE:{lease_obj.get('state')!r}")
    if "access_phase" not in lease_obj or lease_obj.get("access_phase") != "work":
        errors.append(f"LEASE_ACCESS_PHASE_MISSING_OR_NOT_WORK:{lease_obj.get('access_phase')!r}")

    lease_id = str(lease_obj.get("lease_id", "")).strip()
    if not lease_id:
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:missing_lease_id")

    if str(lease_obj.get("holder", "")).strip() != expected_executor_agent_id:
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:holder_mismatch")
    if str(lease_obj.get("run_id", "")).strip() != expected_executor_run_id:
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:run_id_mismatch")

    started_at = lease_obj.get("started_at")
    expires_at = lease_obj.get("expires_at")
    if (
        not isinstance(started_at, (int, float))
        or isinstance(started_at, bool)
        or not isinstance(expires_at, (int, float))
        or isinstance(expires_at, bool)
        or float(expires_at) <= float(started_at)
    ):
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:invalid_lease_bounds")
    else:
        if observed_now_epoch > float(expires_at):
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:lease_expired_at_observed_clock")
        if (
            capture_start_epoch is not None
            and capture_start_epoch < float(started_at) - MAX_CLOCK_SKEW_SECONDS
        ):
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:capture_before_lease_start")
        if capture_end_epoch is not None and capture_end_epoch > float(expires_at):
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:capture_after_lease_expiry")

    devices = lease_obj.get("devices")
    if not isinstance(devices, list) or not devices:
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:missing_devices")
    else:
        matched_dev = False
        for d in devices:
            if not isinstance(d, dict):
                continue
            if d.get("restricted") is not False:
                errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:restricted_device_in_lease")
            if (
                d.get("device_id") == expected_serial or d.get("endpoint") == expected_serial
            ) and d.get("restricted") is False:
                matched_dev = True
        if not matched_dev:
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:serial_not_in_lease_devices")

    binding = lease_obj.get("binding")
    if not isinstance(binding, dict):
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:missing_binding")
    else:
        if str(binding.get("issue_id", "")).strip() != expected_issue_id:
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:binding_issue_id_mismatch")
        if str(binding.get("run_id", "")).strip() != expected_executor_run_id:
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:binding_run_id_mismatch")
        if str(binding.get("agent_id", "")).strip() != expected_executor_agent_id:
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:binding_agent_id_mismatch")

    grants = lease_obj.get("grants")
    if not isinstance(grants, list) or not grants:
        errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:missing_grants")
    else:
        matched_grant = False
        for g in grants:
            if not isinstance(g, dict):
                continue
            g_start = g.get("granted_at")
            g_exp = g.get("expires_at")
            if (
                (g.get("device_id") == expected_serial)
                and str(g.get("agent_id", "")).strip() == expected_executor_agent_id
                and str(g.get("run_id", "")).strip() == expected_executor_run_id
                and str(g.get("issue_id", "")).strip() in (expected_issue_id, expected_issue_key)
                and str(g.get("reference", "")).strip() == expected_window_id
                and isinstance(g_start, (int, float))
                and not isinstance(g_start, bool)
                and isinstance(g_exp, (int, float))
                and not isinstance(g_exp, bool)
                and observed_now_epoch <= float(g_exp)
                and (
                    capture_start_epoch is None
                    or capture_start_epoch >= float(g_start) - MAX_CLOCK_SKEW_SECONDS
                )
                and (capture_end_epoch is None or capture_end_epoch <= float(g_exp))
            ):
                matched_grant = True
        if not matched_grant:
            errors.append("MISSING_OR_INVALID_LIVE_LEASE_EVIDENCE:no_covering_window_grant")

    if inventory_obj is not None:
        if not _is_fresh_epoch(
            inventory_mtime,
            observed_now_epoch=observed_now_epoch,
            max_age_seconds=max_age_seconds,
        ):
            errors.append("STALE_INVENTORY_SNAPSHOT_EXCEEDS_MAX_AGE")
        if (
            not isinstance(inventory_obj, dict)
            or inventory_obj.get("admission_available") is not True
        ):
            errors.append("INVENTORY_ADMISSION_NOT_AVAILABLE")
        else:
            inv_devs = (
                inventory_obj.get("devices")
                if isinstance(inventory_obj.get("devices"), list)
                else []
            )
            matched_inv = False
            for d in inv_devs:
                if not isinstance(d, dict):
                    continue
                aliases = d.get("aliases") if isinstance(d.get("aliases"), list) else []
                if d.get("device_id") == expected_serial or expected_serial in aliases:
                    inv_lease = d.get("lease") if isinstance(d.get("lease"), dict) else {}
                    if (
                        d.get("restricted") is False
                        and d.get("eligible") is True
                        and inv_lease.get("lease_id") == lease_id
                        and inv_lease.get("state") == "active"
                        and inv_lease.get("run_id") == expected_executor_run_id
                    ):
                        matched_inv = True
            if not matched_inv:
                errors.append("INVENTORY_DEVICE_LEASE_MISMATCH")

    return errors


def validate_active_runs_snapshot(
    raw_runs_obj: Any,
    *,
    snapshot_mtime: float | None,
    observed_now_epoch: float,
    max_age_seconds: float,
    expected_issue_id: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    capture_end_epoch: float | None,
) -> list[str]:
    """Validate genuine `"$MULTICA_CLI_PATH" issue runs <id> --active --output json` output (F2/F3)."""
    errors: list[str] = []
    if (
        isinstance(raw_runs_obj, dict)
        and raw_runs_obj.get("producer") == "multica_cli.issue_runs_active.v1"
        and isinstance(raw_runs_obj.get("runs"), list)
    ):
        obs_ep = _parse_iso_utc_to_epoch(raw_runs_obj.get("observed_at_utc"))
        if not _is_fresh_epoch(
            obs_ep,
            observed_now_epoch=observed_now_epoch,
            max_age_seconds=max_age_seconds,
        ):
            errors.append("STALE_ACTIVE_RUNS_SNAPSHOT_EXCEEDS_MAX_AGE:observed_at_utc")
        runs_list = raw_runs_obj["runs"]
    elif isinstance(raw_runs_obj, list):
        runs_list = raw_runs_obj
    else:
        return ["EXECUTOR_RUN_NOT_ACTIVE:invalid_runs_schema"]

    if not _is_fresh_epoch(
        snapshot_mtime,
        observed_now_epoch=observed_now_epoch,
        max_age_seconds=max_age_seconds,
    ):
        errors.append("STALE_ACTIVE_RUNS_SNAPSHOT_EXCEEDS_MAX_AGE:file_mtime")

    matched = False
    for r in runs_list:
        if not isinstance(r, dict):
            continue
        if (
            str(r.get("id", "")).strip() == expected_executor_run_id
            and str(r.get("issue_id", "")).strip() == expected_issue_id
            and str(r.get("agent_id", "")).strip() == expected_executor_agent_id
            and str(r.get("status", "")).strip() == "running"
            and r.get("completed_at") is None
        ):
            started_ep = _parse_iso_utc_to_epoch(r.get("started_at"))
            if started_ep is not None and started_ep <= observed_now_epoch + MAX_CLOCK_SKEW_SECONDS:
                if (
                    capture_end_epoch is None
                    or started_ep <= capture_end_epoch + MAX_CLOCK_SKEW_SECONDS
                ):
                    matched = True
    if not matched:
        errors.append(f"EXECUTOR_RUN_NOT_ACTIVE:{expected_executor_run_id}")
    return errors


def validate_structured_authority(
    auth_obj: Any,
    *,
    snapshot_mtime: float | None,
    observed_now_epoch: float,
    max_age_seconds: float,
    expected_issue_id: str,
    expected_issue_key: str,
    expected_serial: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    expected_window_id: str,
    capture_start_epoch: float | None,
    capture_end_epoch: float | None,
    expected_lease_id: str | None = None,
) -> tuple[list[str], str | None]:
    """Validate structured admission & revocation authority (`artemis.android_device_authority.v1`) with zero prose regex (F2)."""
    errors: list[str] = []
    if not isinstance(auth_obj, dict):
        return ["STRUCTURED_AUTHORITY_INVALID:not_json_object"], None

    if auth_obj.get("schema_version") != STRUCTURED_AUTHORITY_SCHEMA_V1:
        errors.append(f"STRUCTURED_AUTHORITY_UNSUPPORTED_SCHEMA:{auth_obj.get('schema_version')!r}")

    producer = auth_obj.get("producer")
    if not isinstance(producer, str) or not producer.strip():
        errors.append("STRUCTURED_AUTHORITY_MISSING_PRODUCER")

    obs_ep = _parse_iso_utc_to_epoch(auth_obj.get("observed_at_utc"))
    if not _is_fresh_epoch(
        obs_ep,
        observed_now_epoch=observed_now_epoch,
        max_age_seconds=max_age_seconds,
    ):
        errors.append("STALE_AUTHORITY_SNAPSHOT_EXCEEDS_MAX_AGE:observed_at_utc")
    if not _is_fresh_epoch(
        snapshot_mtime,
        observed_now_epoch=observed_now_epoch,
        max_age_seconds=max_age_seconds,
    ):
        errors.append("STALE_AUTHORITY_SNAPSHOT_EXCEEDS_MAX_AGE:file_mtime")

    if str(auth_obj.get("authority_agent_id", "")).strip() != SOL_AGENT_ID:
        errors.append("STRUCTURED_AUTHORITY_NOT_ISSUED_BY_ANDROID_SQUAD_LEADER")

    if auth_obj.get("revoked") is not False or auth_obj.get("revoked_at_utc") is not None:
        errors.append("AUTHORITY_REVOKED")
    if auth_obj.get("status") != "ADMITTED":
        errors.append(f"AUTHORITY_NOT_ADMITTED:{auth_obj.get('status')!r}")
    if auth_obj.get("mutation_scope") != "ADMITTED":
        errors.append(f"AUTHORITY_MUTATION_NOT_ADMITTED:{auth_obj.get('mutation_scope')!r}")
    if auth_obj.get("android_log_scope", "NONE") != "NONE":
        errors.append("AUTHORITY_UNSUPPORTED_BROAD_ANDROID_LOG_SCOPE")

    if str(auth_obj.get("issue_id", "")).strip() != expected_issue_id:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:issue_id")
    if str(auth_obj.get("issue_key", "")).strip() != expected_issue_key:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:issue_key")
    if str(auth_obj.get("serial", "")).strip() != expected_serial:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:serial")
    if str(auth_obj.get("executor_agent_id", "")).strip() != expected_executor_agent_id:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:executor_agent_id")
    if str(auth_obj.get("executor_run_id", "")).strip() != expected_executor_run_id:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:executor_run_id")
    if str(auth_obj.get("window_id", "")).strip() != expected_window_id:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:window_id")

    auth_lease_id = str(auth_obj.get("lease_id", "")).strip() or None
    if auth_lease_id is None:
        errors.append("STRUCTURED_AUTHORITY_MISSING_LEASE_ID")
    elif expected_lease_id is not None and auth_lease_id != expected_lease_id:
        errors.append("STRUCTURED_AUTHORITY_BINDING_MISMATCH:lease_id")

    win_start = _parse_iso_utc_to_epoch(auth_obj.get("window_start_utc"))
    win_exp = _parse_iso_utc_to_epoch(auth_obj.get("window_expires_utc"))
    if win_start is None or win_exp is None or win_exp <= win_start:
        errors.append("STRUCTURED_AUTHORITY_INVALID_WINDOW_BOUNDS")
    else:
        if observed_now_epoch > win_exp:
            errors.append("STRUCTURED_AUTHORITY_WINDOW_EXPIRED_AT_OBSERVED_CLOCK")
        if (
            capture_start_epoch is not None
            and capture_start_epoch < win_start - MAX_CLOCK_SKEW_SECONDS
        ):
            errors.append("STRUCTURED_AUTHORITY_CAPTURE_BEFORE_WINDOW_START")
        if capture_end_epoch is not None and capture_end_epoch > win_exp:
            errors.append("STRUCTURED_AUTHORITY_CAPTURE_AFTER_WINDOW_EXPIRY")

    return errors, auth_lease_id


def _extract_che11783_ok_field(container: Any, key: str) -> tuple[bool, Any]:
    if not isinstance(container, dict):
        return False, None
    entry = container.get(key)
    if not isinstance(entry, dict) or entry.get("status") != "ok":
        return False, None
    return True, entry.get("value")


def _validate_che11783_lease_binding(
    lb: Any,
    *,
    label: str,
    expected_issue_id: str,
    expected_serial: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    expected_lease_id: str | None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(lb, dict):
        return [f"CHE11783_EVIDENCE_INVALID:{label}:missing_lease_binding"]
    if lb.get("handoff_present") is not True or lb.get("handoff_verified") is not True:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:handoff_not_verified")
    if lb.get("phase") != "work":
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:phase_not_work")
    if str(lb.get("issue_id", "")).strip() != expected_issue_id:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:issue_id_mismatch")
    if str(lb.get("agent_id", "")).strip() != expected_executor_agent_id:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:agent_id_mismatch")
    if str(lb.get("lease_run_id", "")).strip() != expected_executor_run_id:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:lease_run_id_mismatch")
    if expected_lease_id and str(lb.get("lease_id", "")).strip() != expected_lease_id:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:lease_id_mismatch")
    if lb.get("device_id") and str(lb.get("device_id", "")).strip() != expected_serial:
        errors.append(f"CHE11783_EVIDENCE_INVALID:{label}:device_id_mismatch")
    return errors


def validate_che11783_device_evidence(
    *,
    apk_identity_obj: Any,
    pre_diag_obj: Any,
    post_diag_obj: Any,
    observed_now_epoch: float,
    max_age_seconds: float,
    expected_issue_id: str,
    expected_serial: str,
    expected_package: str,
    expected_apk_sha256: str,
    expected_signer_sha256: str,
    expected_executor_agent_id: str,
    expected_executor_run_id: str,
    expected_lease_id: str | None,
    capture_start_epoch: float | None,
    capture_stop_epoch: float | None,
) -> list[str]:
    """Validate verbatim CHE-11783 `artemis.apk_identity.v1` and pre/post `artemis.device_diagnostics.v1` receipts (F3)."""
    errors: list[str] = []

    # 1. Verbatim `artemis.apk_identity.v1` (`apk_identity.json`)
    if not isinstance(apk_identity_obj, dict):
        errors.append("CHE11783_EVIDENCE_INVALID:apk_identity_not_object")
    else:
        if apk_identity_obj.get("schema_version") != CHE11783_APK_IDENTITY_SCHEMA_V1:
            errors.append(
                f"CHE11783_EVIDENCE_UNSUPPORTED_APK_SCHEMA:{apk_identity_obj.get('schema_version')!r}"
            )
        if apk_identity_obj.get("operation") != "installed_apk_identity":
            errors.append("CHE11783_EVIDENCE_INVALID:apk_identity_unexpected_operation")
        if apk_identity_obj.get("report_sha256") != _canonical_sha256(apk_identity_obj):
            errors.append("CHE11783_EVIDENCE_INVALID:apk_identity_sha256_integrity_mismatch")

        apk_rec_ep = _parse_iso_utc_to_epoch(apk_identity_obj.get("recorded_at_utc"))
        if not _is_fresh_epoch(
            apk_rec_ep,
            observed_now_epoch=observed_now_epoch,
            max_age_seconds=max_age_seconds,
        ):
            errors.append("STALE_DEVICE_EVIDENCE_EXCEEDS_MAX_AGE:apk_identity")

        if apk_identity_obj.get("serial") != expected_serial:
            errors.append("CHE11783_EVIDENCE_INVALID:apk_identity_serial_mismatch")
        if apk_identity_obj.get("package") != expected_package:
            errors.append("CHE11783_EVIDENCE_INVALID:apk_identity_package_mismatch")

        errors.extend(
            _validate_che11783_lease_binding(
                apk_identity_obj.get("lease_binding"),
                label="apk_identity",
                expected_issue_id=expected_issue_id,
                expected_serial=expected_serial,
                expected_executor_agent_id=expected_executor_agent_id,
                expected_executor_run_id=expected_executor_run_id,
                expected_lease_id=expected_lease_id,
            )
        )

        summary = apk_identity_obj.get("summary")
        if (
            not isinstance(summary, dict)
            or summary.get("status") != "passed"
            or summary.get("unexpected_splits") is not False
            or summary.get("base_sha256_matched") is not True
            or summary.get("signer_matched") is not True
        ):
            errors.append("APK_OR_SIGNER_IDENTITY_MISMATCH:summary_not_passed")

        installed = apk_identity_obj.get("installed")
        if not isinstance(installed, dict):
            errors.append("APK_OR_SIGNER_IDENTITY_MISMATCH:missing_installed")
        else:
            base_sha = str(installed.get("base_sha256", "")).strip().lower()
            signers = [
                str(s).strip().lower()
                for s in (installed.get("signer_sha256s") or [])
                if isinstance(s, str)
            ]
            if (
                base_sha != expected_apk_sha256.lower()
                or expected_signer_sha256.lower() not in signers
            ):
                errors.append("APK_OR_SIGNER_IDENTITY_MISMATCH:digest_mismatch")

    # 2. Verbatim pre & post `artemis.device_diagnostics.v1` (`device_diagnostics.json`)
    extracted: dict[str, dict[str, Any]] = {}
    for bracket, diag_obj in (
        ("pre_diagnostics", pre_diag_obj),
        ("post_diagnostics", post_diag_obj),
    ):
        if not isinstance(diag_obj, dict):
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_not_object")
            continue
        if diag_obj.get("schema_version") != CHE11783_DEVICE_DIAGNOSTICS_SCHEMA_V1:
            errors.append(
                f"CHE11783_EVIDENCE_UNSUPPORTED_DIAG_SCHEMA:{bracket}:{diag_obj.get('schema_version')!r}"
            )
        if diag_obj.get("operation") != "read_only_device_diagnostics":
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_unexpected_operation")
        if diag_obj.get("mutated_device_state") is not False:
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_mutated_device_state")
        if diag_obj.get("report_sha256") != _canonical_sha256(diag_obj):
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_sha256_integrity_mismatch")

        rec_ep = _parse_iso_utc_to_epoch(diag_obj.get("recorded_at_utc"))
        if not _is_fresh_epoch(
            rec_ep,
            observed_now_epoch=observed_now_epoch,
            max_age_seconds=max_age_seconds,
        ):
            errors.append(f"STALE_DEVICE_EVIDENCE_EXCEEDS_MAX_AGE:{bracket}")
        elif rec_ep is not None:
            if (
                bracket == "pre_diagnostics"
                and capture_start_epoch is not None
                and rec_ep > capture_start_epoch + MAX_CLOCK_SKEW_SECONDS
            ):
                errors.append(
                    "CHE11783_EVIDENCE_INVALID:pre_diagnostics_recorded_after_capture_start"
                )
            if (
                bracket == "post_diagnostics"
                and capture_stop_epoch is not None
                and rec_ep < capture_stop_epoch - MAX_CLOCK_SKEW_SECONDS
            ):
                errors.append(
                    "CHE11783_EVIDENCE_INVALID:post_diagnostics_recorded_before_capture_stop"
                )

        if diag_obj.get("serial") != expected_serial:
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_serial_mismatch")
        if diag_obj.get("package") != expected_package:
            errors.append(f"CHE11783_EVIDENCE_INVALID:{bracket}_package_mismatch")

        errors.extend(
            _validate_che11783_lease_binding(
                diag_obj.get("lease_binding"),
                label=bracket,
                expected_issue_id=expected_issue_id,
                expected_serial=expected_serial,
                expected_executor_agent_id=expected_executor_agent_id,
                expected_executor_run_id=expected_executor_run_id,
                expected_lease_id=expected_lease_id,
            )
        )

        d_sum = diag_obj.get("summary")
        if (
            not isinstance(d_sum, dict)
            or d_sum.get("status") != "passed"
            or d_sum.get("mandatory_device_identity_ok") is not True
            or d_sum.get("package_dexopt_ok") is not True
        ):
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_summary_not_passed")

        dev_sec = diag_obj.get("device")
        bat_sec = diag_obj.get("battery")
        thm_sec = diag_obj.get("thermal")
        dsp_sec = diag_obj.get("display")
        dex_sec = diag_obj.get("art_dexopt")

        ok_api, api_lvl = _extract_che11783_ok_field(dev_sec, "api_level")
        if not ok_api or type(api_lvl) is not int or api_lvl < 28:
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_invalid_api_level")

        ok_loc, locale_val = _extract_che11783_ok_field(dev_sec, "locale")
        if (
            not ok_loc
            or not isinstance(locale_val, str)
            or not locale_val.strip()
            or locale_val.strip().lower() == "unknown"
        ):
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_unknown_locale")

        ok_wake, wake_val = _extract_che11783_ok_field(dsp_sec, "wakefulness")
        ok_scr, scr_val = _extract_che11783_ok_field(dsp_sec, "screen_power_state")
        if not ok_wake or wake_val != "Awake" or not ok_scr or scr_val != "ON":
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_not_awake_screen_on")

        ok_lvl, bat_lvl = _extract_che11783_ok_field(bat_sec, "level")
        ok_scl, bat_scl = _extract_che11783_ok_field(bat_sec, "scale")
        scale_num = bat_scl if (ok_scl and type(bat_scl) is int and bat_scl > 0) else 100
        if not ok_lvl or type(bat_lvl) is not int or (bat_lvl * 100.0 / scale_num) < 30.0:
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_battery_below_30_or_unknown")

        ok_tmp, temp_c = _extract_che11783_ok_field(bat_sec, "temperature_c")
        if not ok_tmp or type(temp_c) not in (int, float) or not (5.0 <= float(temp_c) <= 38.0):
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_temp_out_of_bounds")

        ok_thm, thm_val = _extract_che11783_ok_field(thm_sec, "thermal_status")
        if ok_thm:
            code = thm_val.get("code") if isinstance(thm_val, dict) else None
            if type(code) is not int or code not in (0, 1):
                errors.append(
                    f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_thermal_throttled_or_invalid"
                )
        else:
            if not ok_tmp or type(temp_c) not in (int, float) or float(temp_c) > 36.0:
                errors.append(
                    f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_thermal_unavailable_and_temp_gt_36c"
                )

        ok_inst, pkg_inst = _extract_che11783_ok_field(dex_sec, "package_installed")
        ok_flt, comp_filter = _extract_che11783_ok_field(dex_sec, "compiler_filter")
        if (
            not ok_inst
            or pkg_inst is not True
            or not ok_flt
            or not isinstance(comp_filter, str)
            or not comp_filter.strip()
            or comp_filter.strip().lower() == "unknown"
        ):
            errors.append(f"UNKNOWN_OR_INVALID_DEVICE_STATE:{bracket}_unknown_dexopt_filter")

        extracted[bracket] = {
            "locale": locale_val,
            "compiler_filter": comp_filter,
            "temp_c": float(temp_c) if (ok_tmp and type(temp_c) in (int, float)) else None,
        }

    if "pre_diagnostics" in extracted and "post_diagnostics" in extracted:
        pre_e = extracted["pre_diagnostics"]
        post_e = extracted["post_diagnostics"]
        if pre_e["locale"] != post_e["locale"]:
            errors.append("MATERIAL_DEVICE_STATE_DRIFT:locale_changed")
        if pre_e["compiler_filter"] != post_e["compiler_filter"]:
            errors.append("MATERIAL_DEVICE_STATE_DRIFT:compiler_filter_changed")
        if (
            pre_e["temp_c"] is not None
            and post_e["temp_c"] is not None
            and abs(post_e["temp_c"] - pre_e["temp_c"]) > 5.0
        ):
            errors.append("MATERIAL_DEVICE_STATE_DRIFT:temperature_delta_gt_5c")

    return errors


def validate_trace_export_bundle(
    *,
    package_root: Path,
    mode: str,
    issue_id: str,
    issue_key: str,
    serial: str,
    package: str,
    component: str,
    executor_agent_id: str,
    executor_run_id: str,
    window_id: str,
    expected_apk_sha256: str,
    expected_signer_sha256: str,
    expected_runner_sha: str,
    expected_config_sha256: str | None = None,
    ui_framework: str = "flutter",
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    trace_path: Path,
    config_pb_path: Path,
    export_receipt_path: Path | None = None,
    lease_json_path: Path | None = None,
    inventory_json_path: Path | None = None,
    active_runs_json_path: Path | None = None,
    authority_json_path: Path | None = None,
    admission_root_id: str | None = None,
    expected_admission_body_sha256: str | None = None,
    lease_id: str | None = None,
    operator_window_json_path: Path | None = None,
    admission_receipt_out_path: Path | None = None,
    authority_multica_cli_path: str | None = None,
    authority_device_lease_bin_path: str | None = None,
    authority_runner_fn: CliRunnerFn | None = None,
    authority_clock_fn: ClockPairFn | None = None,
    apk_identity_json_path: Path | None = None,
    pre_diagnostics_json_path: Path | None = None,
    post_diagnostics_json_path: Path | None = None,
    device_state_json_path: Path | None = None,
    trace_processor_bin: Path | None = None,
    out_report_path: Path | None = None,
    observed_now_epoch: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run complete fail-closed host validation on an exported Perfetto cold-start bundle (v2)."""
    errors: list[str] = []
    now_epoch = float(observed_now_epoch) if observed_now_epoch is not None else time.time()

    if mode not in ("production", "fixture-self-test"):
        errors.append(f"INVALID_VALIDATION_MODE:{mode!r}")

    if (
        type(max_age_seconds) not in (int, float)
        or isinstance(max_age_seconds, bool)
        or not math.isfinite(max_age_seconds)
        or not (MIN_MAX_AGE_SECONDS <= float(max_age_seconds) <= MAX_MAX_AGE_SECONDS)
    ):
        errors.append(f"INVALID_MAX_AGE_SECONDS:{max_age_seconds!r}")
        clean_max_age = DEFAULT_MAX_AGE_SECONDS
    else:
        clean_max_age = float(max_age_seconds)

    try:
        clean_serial = validate_serial(serial)
        clean_pkg = validate_package(package)
        clean_comp, _, _ = validate_component(component, expected_package=clean_pkg)
        clean_fw = validate_ui_framework(ui_framework)
    except TraceConfigError as exc:
        errors.append(f"INVALID_TARGET_IDENTIFIER:{exc}")
        clean_serial, clean_pkg, clean_comp, clean_fw = serial, package, component, ui_framework

    if clean_serial in STANDING_RESTRICTED_SERIALS:
        errors.append(f"RESTRICTED_SERIAL_FORBIDDEN:{clean_serial}")

    if not UUID_RE.fullmatch(issue_id.strip()):
        errors.append(f"INVALID_ISSUE_ID:{issue_id!r}")
    if not UUID_RE.fullmatch(executor_agent_id.strip()):
        errors.append(f"INVALID_EXECUTOR_AGENT_ID:{executor_agent_id!r}")
    if not UUID_RE.fullmatch(executor_run_id.strip()):
        errors.append(f"INVALID_EXECUTOR_RUN_ID:{executor_run_id!r}")
    if not isinstance(window_id, str) or not window_id.strip():
        errors.append("INVALID_WINDOW_ID")
    if not SHA256_RE.fullmatch(expected_apk_sha256.strip().lower()):
        errors.append("INVALID_EXPECTED_APK_SHA256")
    if not SHA256_RE.fullmatch(expected_signer_sha256.strip().lower()):
        errors.append("INVALID_EXPECTED_SIGNER_SHA256")
    if not COMMIT_SHA_RE.fullmatch(expected_runner_sha.strip().lower()):
        errors.append("INVALID_EXPECTED_RUNNER_SHA")

    # STEP 1 (F1): Enforce config .pb, SQL template, provenance, and trace_processor_shell pins BEFORE execution!
    effective_tp = (
        trace_processor_bin
        if trace_processor_bin is not None
        else (package_root / "trace_processor_shell")
    )
    pin_errors, pinned_hashes = verify_pinned_tools_and_config(
        package_root=package_root,
        config_pb_path=config_pb_path,
        expected_package=clean_pkg,
        expected_config_sha256=expected_config_sha256,
        trace_processor_bin=effective_tp,
    )
    errors.extend(pin_errors)
    pins_verified_clean = len(pin_errors) == 0

    actual_cfg_sha = pinned_hashes.get("config_pb_sha256", "")
    template_sql_sha = pinned_hashes.get("template_sql_sha256", "")

    # Verify trace file exists and hash it
    actual_trace_sha = ""
    actual_trace_size = 0
    if trace_path.is_symlink() or not trace_path.is_file():
        errors.append(f"MISSING_PRODUCER_BLOCKED:startup_pftrace:{trace_path}")
    else:
        actual_trace_sha, actual_trace_size = _sha256_file(trace_path)
        if actual_trace_size <= 0:
            errors.append("EMPTY_TRACE_FILE")

    # STEP 2 (F3): Load genuine producer outputs; missing producer fails closed as BLOCKED without hand-made JSON
    receipt_obj: Any = None
    receipt_sha = ""
    if export_receipt_path is None:
        errors.append("MISSING_PRODUCER_BLOCKED:export_receipt_che11780")
    else:
        receipt_obj, receipt_sha, _, rec_err = _load_json_with_mtime(
            export_receipt_path, "export_receipt_che11780"
        )
        if rec_err:
            errors.append(rec_err)

    use_live_cli_authority = (
        admission_root_id is not None and expected_admission_body_sha256 is not None
    )

    lease_obj: Any = None
    lease_sha = ""
    lease_mtime: float | None = None
    if lease_json_path is None:
        if not use_live_cli_authority:
            errors.append("MISSING_PRODUCER_BLOCKED:dlp1_device_lease_status")
    else:
        lease_obj, lease_sha, lease_mtime, l_err = _load_json_with_mtime(
            lease_json_path, "dlp1_device_lease_status"
        )
        if l_err:
            errors.append(l_err)

    inv_obj: Any = None
    inv_sha = ""
    inv_mtime: float | None = None
    if inventory_json_path is not None:
        inv_obj, inv_sha, inv_mtime, i_err = _load_json_with_mtime(
            inventory_json_path, "dlp1_device_lease_inventory"
        )
        if i_err:
            errors.append(i_err)

    runs_obj: Any = None
    runs_sha = ""
    runs_mtime: float | None = None
    if active_runs_json_path is None:
        if not use_live_cli_authority:
            errors.append("MISSING_PRODUCER_BLOCKED:multica_active_runs")
    else:
        runs_obj, runs_sha, runs_mtime, r_err = _load_json_with_mtime(
            active_runs_json_path, "multica_active_runs"
        )
        if r_err:
            errors.append(r_err)

    auth_obj: Any = None
    auth_sha = ""
    auth_mtime: float | None = None
    if mode == "production":
        if authority_json_path is not None:
            auth_obj, auth_sha, auth_mtime, a_err = _load_json_with_mtime(
                authority_json_path, "structured_admission_authority"
            )
            if a_err:
                errors.append(a_err)
            errors.append("SUPPLIED_AUTHORITY_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION")
        if not use_live_cli_authority:
            errors.append(
                "MISSING_PRODUCER_BLOCKED:structured_admission_authority:"
                "require_live_cli_admission_root_id_and_body_sha256"
            )
    elif not use_live_cli_authority:
        if authority_json_path is None:
            errors.append(
                "MISSING_PRODUCER_BLOCKED:structured_admission_authority:"
                "awaiting_x99_codex_sol_structured_producer"
            )
        else:
            auth_obj, auth_sha, auth_mtime, a_err = _load_json_with_mtime(
                authority_json_path, "structured_admission_authority"
            )
            if a_err:
                errors.append(a_err)

    apk_id_obj: Any = None
    pre_diag_obj: Any = None
    post_diag_obj: Any = None
    device_evidence_hashes: dict[str, str | None] = {
        "apk_identity_json_sha256": None,
        "pre_diagnostics_json_sha256": None,
        "post_diagnostics_json_sha256": None,
        "device_state_bundle_sha256": None,
    }
    if (
        apk_identity_json_path is not None
        or pre_diagnostics_json_path is not None
        or post_diagnostics_json_path is not None
    ):
        if apk_identity_json_path is None:
            errors.append("MISSING_PRODUCER_BLOCKED:device_evidence:apk_identity_che11783")
        else:
            apk_id_obj, apk_sha, _, apk_err = _load_json_with_mtime(
                apk_identity_json_path, "device_evidence_apk_identity_che11783"
            )
            device_evidence_hashes["apk_identity_json_sha256"] = apk_sha or None
            if apk_err:
                errors.append(apk_err)
        if pre_diagnostics_json_path is None:
            errors.append("MISSING_PRODUCER_BLOCKED:device_evidence:pre_diagnostics_che11783")
        else:
            pre_diag_obj, pre_sha, _, pre_err = _load_json_with_mtime(
                pre_diagnostics_json_path, "device_evidence_pre_diagnostics_che11783"
            )
            device_evidence_hashes["pre_diagnostics_json_sha256"] = pre_sha or None
            if pre_err:
                errors.append(pre_err)
        if post_diagnostics_json_path is None:
            errors.append("MISSING_PRODUCER_BLOCKED:device_evidence:post_diagnostics_che11783")
        else:
            post_diag_obj, post_sha, _, post_err = _load_json_with_mtime(
                post_diagnostics_json_path, "device_evidence_post_diagnostics_che11783"
            )
            device_evidence_hashes["post_diagnostics_json_sha256"] = post_sha or None
            if post_err:
                errors.append(post_err)
    elif device_state_json_path is not None:
        ds_bundle, ds_sha, _, ds_err = _load_json_with_mtime(
            device_state_json_path, "device_evidence_che11783"
        )
        device_evidence_hashes["device_state_bundle_sha256"] = ds_sha or None
        if ds_err:
            errors.append(ds_err)
        elif isinstance(ds_bundle, dict):
            apk_id_obj = ds_bundle.get("apk_identity")
            pre_diag_obj = ds_bundle.get("pre_diagnostics")
            post_diag_obj = ds_bundle.get("post_diagnostics")
        else:
            errors.append("CHE11783_EVIDENCE_INVALID:bundle_not_object")
    else:
        errors.append(
            "MISSING_PRODUCER_BLOCKED:device_evidence_che11783:"
            "require_apk_identity_and_pre_post_device_diagnostics"
        )

    synthetic_detected = any(
        _has_synthetic_marker(o)
        for o in (receipt_obj, lease_obj, auth_obj, apk_id_obj, pre_diag_obj, post_diag_obj)
    )
    if mode == "production" and synthetic_detected:
        errors.append("SYNTHETIC_EVIDENCE_FORBIDDEN_IN_PRODUCTION")

    capture_start_epoch: float | None = None
    capture_stop_epoch: float | None = None
    capture_end_epoch: float | None = None
    expected_post_launch_pid: int | None = None

    # Validate CHE-11780 `artemis.perfetto_startup_trace.v1`
    if receipt_obj is not None:
        if not isinstance(receipt_obj, dict):
            errors.append("INVALID_EXPORT_RECEIPT:not_json_object")
        elif receipt_obj.get("schema_version") != ARTEMIS_MANIFEST_SCHEMA_V1:
            errors.append(
                f"UNSUPPORTED_EXPORT_RECEIPT_SCHEMA:{receipt_obj.get('schema_version')!r}"
            )
        else:
            rec_report_sha = receipt_obj.get("report_sha256")
            if not isinstance(rec_report_sha, str) or rec_report_sha != _canonical_sha256(
                receipt_obj
            ):
                errors.append("EXPORT_MANIFEST_SHA256_INTEGRITY_MISMATCH")
            if receipt_obj.get("operation") != "perfetto_startup_trace":
                errors.append(
                    f"EXPORT_MANIFEST_UNEXPECTED_OPERATION:{receipt_obj.get('operation')!r}"
                )
            if receipt_obj.get("serial") != clean_serial:
                errors.append("EXPORT_MANIFEST_SERIAL_MISMATCH")
            if receipt_obj.get("package") != clean_pkg:
                errors.append("EXPORT_MANIFEST_PACKAGE_MISMATCH")
            if receipt_obj.get("component") != clean_comp:
                errors.append("EXPORT_MANIFEST_COMPONENT_MISMATCH")
            if not isinstance(receipt_obj.get("run_id"), str) or not receipt_obj["run_id"].strip():
                errors.append("EXPORT_MANIFEST_MISSING_RUN_ID")

            pins = receipt_obj.get("pins") if isinstance(receipt_obj.get("pins"), dict) else {}
            if pins.get("runner_sha") != expected_runner_sha.strip().lower():
                errors.append(
                    f"RUNNER_PIN_MISMATCH:{pins.get('runner_sha')!r}!={expected_runner_sha!r}"
                )

            cfg = receipt_obj.get("config") if isinstance(receipt_obj.get("config"), dict) else {}
            if actual_cfg_sha and cfg.get("sha256") != actual_cfg_sha:
                errors.append("CONFIG_PB_SHA256_MISMATCH")

            pre = (
                receipt_obj.get("preflight")
                if isinstance(receipt_obj.get("preflight"), dict)
                else {}
            )
            if pre.get("traced_state") != "running" or pre.get("traced_probes_state") != "running":
                errors.append("PERFETTO_DAEMON_PREFLIGHT_NOT_RUNNING")

            perf = (
                receipt_obj.get("perfetto") if isinstance(receipt_obj.get("perfetto"), dict) else {}
            )
            if perf.get("exit_code") != 0:
                errors.append(f"PERFETTO_NONZERO_EXIT:{perf.get('exit_code')!r}")

            cleanup = (
                receipt_obj.get("device_cleanup")
                if isinstance(receipt_obj.get("device_cleanup"), dict)
                else {}
            )
            if cleanup.get("removed") is not True or cleanup.get("verified_absent") is not True:
                errors.append("DEVICE_TRACE_CLEANUP_NOT_VERIFIED")

            exp = receipt_obj.get("export") if isinstance(receipt_obj.get("export"), dict) else {}
            if actual_trace_sha and (
                exp.get("trace_sha256") != actual_trace_sha
                or exp.get("size_bytes") != actual_trace_size
            ):
                errors.append("TRACE_SHA256_OR_SIZE_MISMATCH")
            sidecar_name = exp.get("sha256_sidecar")
            if (
                export_receipt_path is not None
                and isinstance(sidecar_name, str)
                and sidecar_name
                and "/" not in sidecar_name
                and "\\" not in sidecar_name
            ):
                sidecar_path = export_receipt_path.parent / sidecar_name
                if sidecar_path.is_file() and not sidecar_path.is_symlink():
                    first_tok = sidecar_path.read_text(encoding="utf-8").strip().split()
                    if not first_tok or first_tok[0] != actual_trace_sha:
                        errors.append("TRACE_SHA256_SIDECAR_MISMATCH")
                else:
                    errors.append(f"MISSING_TRACE_SHA256_SIDECAR:{sidecar_path}")
            else:
                errors.append("MISSING_TRACE_SHA256_SIDECAR:manifest_field_missing")

            lifecycle = (
                receipt_obj.get("lifecycle")
                if isinstance(receipt_obj.get("lifecycle"), dict)
                else {}
            )
            ts_keys = (
                "capture_started_at_utc",
                "capture_ready_at_utc",
                "launch_started_at_utc",
                "launch_completed_at_utc",
                "capture_stopped_at_utc",
                "exported_at_utc",
            )
            epochs = [_parse_iso_utc_to_epoch(lifecycle.get(k)) for k in ts_keys]
            if any(ep is None for ep in epochs):
                errors.append("LAUNCH_TRACE_SYNC_INVALID:missing_or_invalid_lifecycle_utc")
            else:
                ep_floats = [float(ep) for ep in epochs if ep is not None]
                if ep_floats != sorted(ep_floats):
                    errors.append("LAUNCH_TRACE_SYNC_INVALID:non_monotonic_lifecycle_utc")
                capture_start_epoch = ep_floats[0]
                capture_stop_epoch = ep_floats[4]
                capture_end_epoch = ep_floats[5]
                if not _is_fresh_epoch(
                    capture_end_epoch,
                    observed_now_epoch=now_epoch,
                    max_age_seconds=clean_max_age,
                ):
                    errors.append("STALE_EXPORT_RECEIPT_EXCEEDS_MAX_AGE:exported_at_utc")

            rec_ep = _parse_iso_utc_to_epoch(receipt_obj.get("recorded_at_utc"))
            if not _is_fresh_epoch(
                rec_ep,
                observed_now_epoch=now_epoch,
                max_age_seconds=clean_max_age,
            ):
                errors.append("STALE_EXPORT_RECEIPT_EXCEEDS_MAX_AGE:recorded_at_utc")

            launch = (
                receipt_obj.get("launch") if isinstance(receipt_obj.get("launch"), dict) else {}
            )
            parsed_ms, launch_err = _parse_am_start_cold_total_time(
                str(launch.get("stdout", "")),
                str(launch.get("stderr", "")),
                launch.get("exit_code"),
            )
            if (
                parsed_ms is None
                or launch_err is not None
                or launch.get("total_time_ms") != parsed_ms
            ):
                errors.append(f"LAUNCH_CORRELATION_INVALID:{launch_err or 'total_time_mismatch'}")
            raw_pid = launch.get("post_launch_pid")
            if type(raw_pid) is not int or raw_pid <= 0:
                errors.append(f"LAUNCH_CORRELATION_INVALID:missing_post_launch_pid:{raw_pid!r}")
            else:
                expected_post_launch_pid = raw_pid

    resolved_lease_id: str | None = None
    if isinstance(lease_obj, dict):
        inner_lease = (
            lease_obj["status"]
            if (
                lease_obj.get("producer") == "dlp1.device_lease_status.v1"
                and isinstance(lease_obj.get("status"), dict)
            )
            else lease_obj
        )
        resolved_lease_id = str(inner_lease.get("lease_id", "")).strip() or None
        errors.extend(
            validate_dlp1_lease_snapshot(
                lease_obj,
                snapshot_mtime=lease_mtime,
                observed_now_epoch=now_epoch,
                max_age_seconds=clean_max_age,
                expected_issue_id=issue_id.strip(),
                expected_issue_key=issue_key.strip(),
                expected_serial=clean_serial,
                expected_executor_agent_id=executor_agent_id.strip(),
                expected_executor_run_id=executor_run_id.strip(),
                expected_window_id=window_id.strip(),
                capture_start_epoch=capture_start_epoch,
                capture_end_epoch=capture_end_epoch,
                inventory_obj=inv_obj,
                inventory_mtime=inv_mtime,
            )
        )

    if runs_obj is not None:
        errors.extend(
            validate_active_runs_snapshot(
                runs_obj,
                snapshot_mtime=runs_mtime,
                observed_now_epoch=now_epoch,
                max_age_seconds=clean_max_age,
                expected_issue_id=issue_id.strip(),
                expected_executor_agent_id=executor_agent_id.strip(),
                expected_executor_run_id=executor_run_id.strip(),
                capture_end_epoch=capture_end_epoch,
            )
        )

    live_authority_receipt: dict[str, Any] | None = None
    if use_live_cli_authority and pins_verified_clean:
        effective_lease_id = (
            (lease_id.strip() if isinstance(lease_id, str) and lease_id.strip() else None)
            or resolved_lease_id
            or ""
        )
        if not effective_lease_id:
            errors.append("MISSING_LEASE_ID_FOR_LIVE_AUTHORITY_COLLECTION")
        else:
            resolved_lease_id = effective_lease_id
            if mode == "production" and operator_window_json_path is not None:
                errors.append("SUPPLIED_OPERATOR_WINDOW_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION")
                errors.append(
                    "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter:"
                    "no_independently_verified_exporter_exists"
                )
            _, live_authority_receipt = collect_and_verify_live_authority(
                issue_id=issue_id.strip(),
                issue_key=issue_key.strip(),
                admission_root_id=str(admission_root_id).strip(),
                expected_admission_body_sha256=str(expected_admission_body_sha256).strip(),
                serial=clean_serial,
                executor_agent_id=executor_agent_id.strip(),
                executor_run_id=executor_run_id.strip(),
                window_id=window_id.strip(),
                lease_id=effective_lease_id,
                required_operation="validate_export",
                expected_runner_sha=expected_runner_sha.strip(),
                expected_apk_sha256=expected_apk_sha256.strip(),
                expected_signer_sha256=expected_signer_sha256.strip(),
                expected_config_sha256=actual_cfg_sha or expected_config_sha256,
                operator_window_json_path=(
                    None if mode == "production" else operator_window_json_path
                ),
                out_receipt_path=admission_receipt_out_path,
                capture_start_epoch=capture_start_epoch,
                capture_end_epoch=capture_end_epoch,
                multica_cli_path=authority_multica_cli_path,
                device_lease_bin_path=authority_device_lease_bin_path,
                runner_fn=authority_runner_fn,
                clock_fn=authority_clock_fn,
                mode=mode,
            )
            errors.extend(live_authority_receipt.get("errors", []))
            if mode == "production":
                errors.extend(
                    verify_runner_per_operation_authority_checks(
                        export_manifest=receipt_obj if isinstance(receipt_obj, dict) else None,
                        expected_admission_root_id=str(admission_root_id).strip(),
                        expected_admission_body_sha256=str(expected_admission_body_sha256).strip(),
                        expected_lease_id=effective_lease_id,
                        expected_executor_run_id=executor_run_id.strip(),
                        post_export_authority_receipt=live_authority_receipt,
                        mode="production",
                    )
                )
    elif auth_obj is not None and mode == "fixture-self-test":
        auth_errs, auth_lease_id = validate_structured_authority(
            auth_obj,
            snapshot_mtime=auth_mtime,
            observed_now_epoch=now_epoch,
            max_age_seconds=clean_max_age,
            expected_issue_id=issue_id.strip(),
            expected_issue_key=issue_key.strip(),
            expected_serial=clean_serial,
            expected_executor_agent_id=executor_agent_id.strip(),
            expected_executor_run_id=executor_run_id.strip(),
            expected_window_id=window_id.strip(),
            capture_start_epoch=capture_start_epoch,
            capture_end_epoch=capture_end_epoch,
            expected_lease_id=resolved_lease_id,
        )
        errors.extend(auth_errs)
        if resolved_lease_id is None and auth_lease_id is not None:
            resolved_lease_id = auth_lease_id

    if apk_id_obj is not None or pre_diag_obj is not None or post_diag_obj is not None:
        errors.extend(
            validate_che11783_device_evidence(
                apk_identity_obj=apk_id_obj,
                pre_diag_obj=pre_diag_obj,
                post_diag_obj=post_diag_obj,
                observed_now_epoch=now_epoch,
                max_age_seconds=clean_max_age,
                expected_issue_id=issue_id.strip(),
                expected_serial=clean_serial,
                expected_package=clean_pkg,
                expected_apk_sha256=expected_apk_sha256.strip(),
                expected_signer_sha256=expected_signer_sha256.strip(),
                expected_executor_agent_id=executor_agent_id.strip(),
                expected_executor_run_id=executor_run_id.strip(),
                expected_lease_id=resolved_lease_id,
                capture_start_epoch=capture_start_epoch,
                capture_stop_epoch=capture_stop_epoch,
            )
        )

    # STEP 3: Render SQL and execute trace_processor_shell ONLY when all F1 pins verified clean!
    sql_tmpl = package_root / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl"
    sql_analysis: dict[str, Any] | None = None
    rendered_sql_sha = ""
    tp_executed = False

    if (
        pins_verified_clean
        and trace_path.is_file()
        and not trace_path.is_symlink()
        and actual_trace_size > 0
        and not any(e.startswith("INVALID_TARGET_IDENTIFIER") for e in errors)
    ):
        rendered_sql, sql_meta = render_perfetto_sql(
            sql_tmpl,
            package=clean_pkg,
            component=clean_comp,
            ui_framework=clean_fw,
        )
        rendered_sql_sha = sql_meta["rendered_sql_sha256"]

        tmp_sql_dir = out_report_path.parent if out_report_path is not None else trace_path.parent
        tmp_sql_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp_sql = tmp_sql_dir / f".rendered_{uuid.uuid4().hex}.sql"
        try:
            fd = os.open(tmp_sql, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(rendered_sql)
            tp_executed = True
            tp_proc = subprocess.run(
                [str(effective_tp), "--no-ftrace-raw", "-q", str(tmp_sql), str(trace_path)],
                capture_output=True,
                text=True,
                timeout=60.0,
                check=False,
            )
        finally:
            tmp_sql.unlink(missing_ok=True)

        parse_rc, parsed_payload = parse_perfetto_csv_output(
            tp_proc.stdout if tp_proc.returncode == 0 else "",
            package=clean_pkg,
            component=clean_comp,
            ui_framework=clean_fw,
            tp_exit_code=tp_proc.returncode,
        )
        sql_analysis = parsed_payload
        if parse_rc != 0:
            b_status = str(parsed_payload.get("boundary_status", "UNKNOWN"))
            prefix = (
                "TRACE_CAPABILITY_BLOCKED"
                if b_status.startswith("BLOCKED_")
                else "TRACE_ATTRIBUTION_INVALID"
            )
            errors.append(f"{prefix}:{b_status}")
        elif (
            expected_post_launch_pid is not None
            and parsed_payload.get("pid") != expected_post_launch_pid
        ):
            errors.append(
                f"LAUNCH_PID_TRACE_MISMATCH:launch_pid={expected_post_launch_pid}!=trace_pid={parsed_payload.get('pid')}"
            )

    tool_hashes: dict[str, str] = dict(pinned_hashes)
    for rel in (
        "startup_trace_authority.py",
        "startup_trace_config.py",
        "startup_trace_parser.py",
        "startup_trace_validator.py",
        "startup_trace_tool.py",
    ):
        p = package_root / rel
        if p.is_file() and not p.is_symlink():
            tool_hashes[rel] = _sha256_file(p)[0]

    is_valid = len(errors) == 0
    evidence_origin = (
        "host_synthetic_fixture"
        if (mode == "fixture-self-test" or synthetic_detected)
        else "admitted_physical_device"
    )
    prod_eligible = bool(is_valid and mode == "production" and not synthetic_detected)

    report: dict[str, Any] = {
        "schema_version": VALIDATION_SCHEMA_VERSION,
        "verdict": "VALID" if is_valid else "BLOCKED",
        "validation_mode": mode,
        "ui_framework": clean_fw,
        "evidence_origin": evidence_origin,
        "production_qualification_eligible": prod_eligible,
        "snapshot_scope_limit": (
            "post_hoc_snapshots_enforce_freshness_max_age_and_bindings_only;"
            "never_replace_live_per_operation_ARTEMIS_DEVICE_LEASE_HANDOFF"
        ),
        "observed_now_epoch": now_epoch,
        "max_age_seconds": clean_max_age,
        "pins_enforced_before_execution": True,
        "pins_verified_clean": pins_verified_clean,
        "trace_processor_executed": tp_executed,
        "issue_id": issue_id.strip(),
        "issue_key": issue_key.strip(),
        "serial": clean_serial,
        "package": clean_pkg,
        "component": clean_comp,
        "executor_agent_id": executor_agent_id.strip(),
        "executor_run_id": executor_run_id.strip(),
        "window_id": window_id.strip(),
        "hashes": {
            "tools": tool_hashes,
            "template_sql_sha256": template_sql_sha,
            "rendered_sql_sha256": rendered_sql_sha,
            "config_pb_sha256": actual_cfg_sha,
            "trace_sha256": actual_trace_sha,
            "export_receipt_sha256": receipt_sha or None,
            "lease_json_sha256": lease_sha or None,
            "inventory_json_sha256": inv_sha or None,
            "active_runs_json_sha256": runs_sha or None,
            "authority_json_sha256": auth_sha or None,
            "live_authority_receipt_sha256": (
                live_authority_receipt.get("receipt_sha256")
                if isinstance(live_authority_receipt, dict)
                else None
            ),
            **device_evidence_hashes,
        },
        "live_authority_receipt": live_authority_receipt,
        "errors": errors,
        "analysis": sql_analysis if is_valid else {"rejected_analysis": sql_analysis},
    }
    report["report_sha256"] = _canonical_sha256(report)

    if out_report_path is not None:
        _atomic_write_json(out_report_path, report)

    return (0 if is_valid else 2), report
