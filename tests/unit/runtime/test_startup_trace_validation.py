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

"""Failing-first host unit tests for startup Perfetto trace validation v2 (CHE-11805, F1-F7)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from artemis.runtime.startup_trace_validation import (
    startup_trace_config,
    startup_trace_parser,
    startup_trace_tool,
    startup_trace_validator,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE_ROOT = REPO_ROOT / "artemis" / "runtime" / "startup_trace_validation"

TEST_ISSUE_ID = "01a24a83-a05b-7215-8a2a-6d3904ea8e2e"
TEST_ISSUE_KEY = "CHE-11395"
TEST_SERIAL = "2285349f38057ece"
TEST_PKG = "com.dating.swipe.random.match.livestream"
TEST_ACT = "com.example.orange_ui.MainActivity"
TEST_COMPONENT = f"{TEST_PKG}/{TEST_ACT}"
TEST_RUN_ID = "01a25500-1111-7000-8000-000000000001"
TEST_EXEC_AGENT_ID = "df7da71b-a937-4eb1-bf52-b12ac5ee657f"
TEST_EXEC_AGENT_NAME = "x99-codex-luna"
TEST_SOL_AGENT_ID = "5cd75ce5-d323-4004-9779-7e2ccf16bde4"
TEST_WINDOW_ID = "CHE-11395-WIN-02"
TEST_LEASE_ID = "8f4e2b10c9d84a7190e1f2a3b4c5d6e7"
TEST_APK_SHA256 = "04dfab56a8363906990aaed695ddd5238ce11f31fe1d1f0684b2bd726d642afc"
TEST_SIGNER_SHA256 = "055049165d06dbea4fc8c728de0093b14ec1217265636d20dcf89f8e23161ec0"
TEST_RUNNER_SHA = "f2a150e6d2bc74650e0c2199a076ff4009e44846"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _varint(val: int) -> bytes:
    if val < 0:
        val += 1 << 64
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _tag(field_no: int, wire_type: int) -> bytes:
    return _varint((field_no << 3) | wire_type)


def _f_varint(field_no: int, val: int) -> bytes:
    return _tag(field_no, 0) + _varint(val)


def _f_bytes(field_no: int, data: bytes | str) -> bytes:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return _tag(field_no, 2) + _varint(len(raw)) + raw


def _make_clock_snapshot_packet(ts: int) -> bytes:
    c_real = _f_varint(1, 1) + _f_varint(2, ts)
    c_boot = _f_varint(1, 6) + _f_varint(2, ts)
    cs = _f_bytes(1, c_real) + _f_bytes(1, c_boot)
    pkt = _f_varint(8, ts) + _f_bytes(6, cs)
    return _f_bytes(1, pkt)


def _make_process_tree_packet(
    ts: int,
    processes: list[tuple[int, int, str]],
    threads: list[tuple[int, int, str]],
) -> bytes:
    pt = bytearray()
    for pid, ppid, cmd in processes:
        proc = _f_varint(1, pid) + _f_varint(2, ppid) + _f_bytes(3, cmd)
        pt += _f_bytes(1, proc)
    for tid, tgid, name in threads:
        thr = _f_varint(1, tid) + _f_bytes(2, name) + _f_varint(3, tgid)
        pt += _f_bytes(2, thr)
    pkt = _f_varint(8, ts) + _f_bytes(2, bytes(pt))
    return _f_bytes(1, pkt)


def _make_ftrace_print_bundle_packet(events: list[tuple[int, int, str]]) -> bytes:
    bundle = bytearray()
    for ts, pid_tid, buf in events:
        print_ev = _f_varint(1, 0) + _f_bytes(2, buf if buf.endswith("\n") else (buf + "\n"))
        fev = _f_varint(1, ts) + _f_varint(2, pid_tid) + _f_bytes(3, print_ev)
        bundle += _f_bytes(2, fev)
    full_bundle = _f_varint(1, 0) + bytes(bundle)
    pkt = _f_bytes(1, full_bundle)
    return _f_bytes(1, pkt)


def _find_pinned_host_trace_processor() -> Path | None:
    candidates = [
        Path(os.environ.get("ARTEMIS_TRACE_PROCESSOR_BIN", "")),
        Path("/mnt/ssd2/multica-artifacts/che-11395-startup-trace-v2/trace_processor_shell"),
        Path("/mnt/ssd2/multica-artifacts/che-11395-startup-trace-v1/trace_processor_shell"),
    ]
    for cand in candidates:
        if (
            cand.is_file()
            and not cand.is_symlink()
            and cand.stat().st_size == startup_trace_validator.PINNED_TRACE_PROCESSOR_SIZE_BYTES
            and _sha256_bytes(cand.read_bytes())
            == startup_trace_validator.PINNED_TRACE_PROCESSOR_SHA256
        ):
            return cand
    return None


def _build_valid_flutter_cold_trace(
    *, include_flutter_raster_draw: bool = True, include_cold_startup_row: bool = True
) -> bytes:
    ms = 1_000_000
    t = bytearray()
    t += _make_clock_snapshot_packet(50 * ms)
    t += _make_process_tree_packet(
        90 * ms,
        [(1000, 1, "system_server"), (6100, 500, TEST_PKG)],
        [
            (1000, 1000, "system_server"),
            (6100, 6100, TEST_PKG),
            (6118, 6100, "1.ui"),
            (6119, 6100, "1.raster"),
            (6125, 6100, "RenderThread"),
        ],
    )
    events: list[tuple[int, int, str]] = []
    if include_cold_startup_row:
        events.append((100 * ms, 1000, "S|1000|launchingActivity#1|1"))
    events.extend(
        [
            # bindApplication: 120..220 ms (100 ms wall; child 75 ms -> 25 ms self)
            (120 * ms, 6100, "B|6100|bindApplication"),
            (130 * ms, 6100, "B|6100|ContentProvider#FirebaseInitProvider"),
            (205 * ms, 6100, "E|6100"),
            (220 * ms, 6100, "E|6100"),
            # activityStart: 225..285 ms (60 ms wall; child 50 ms -> 10 ms self)
            (225 * ms, 6100, "B|6100|activityStart"),
            (230 * ms, 6100, "B|6100|GeneratedPluginRegistrant.registerWith"),
            (280 * ms, 6100, "E|6100"),
            (285 * ms, 6100, "E|6100"),
            # Early NATIVE SPLASH Choreographer#doFrame + draw + RenderThread DrawFrame at 290..312 ms!
            # In v1 this falsely ended the window at 305 ms!
            (290 * ms, 6100, "B|6100|Choreographer#doFrame 101"),
            (294 * ms, 6100, "B|6100|draw"),
            (302 * ms, 6100, "E|6100"),
            (305 * ms, 6100, "E|6100"),
            (300 * ms, 6125, "B|6100|DrawFrame"),
            (312 * ms, 6125, "E|6100"),
            # Main-thread 3-level nested work BEFORE Flutter's first frame (580..1530 ms = 950 ms wall):
            # depth 0: MethodChannel#RemoteConfig (580..1530 = 950 ms wall, 40 ms self)
            # depth 1: FirebaseRemoteConfig.fetch (600..1510 = 910 ms wall, 30 ms self)
            # depth 2: OkHttp.executeCall (615..1495 = 880 ms wall, 880 ms self)
            (580 * ms, 6100, "B|6100|MethodChannel#RemoteConfig.fetchAndActivate"),
            (600 * ms, 6100, "B|6100|FirebaseRemoteConfig.fetchAndActivate"),
            (615 * ms, 6100, "B|6100|OkHttp.executeCall"),
            (1495 * ms, 6100, "E|6100"),
            (1510 * ms, 6100, "E|6100"),
            (1530 * ms, 6100, "E|6100"),
        ]
    )
    if include_flutter_raster_draw:
        events.extend(
            [
                (1815 * ms, 6118, "B|6100|VsyncProcessCallback"),
                (1828 * ms, 6118, "E|6100"),
                (1829 * ms, 6119, "B|6100|GPURasterizer::Draw"),
                (1846 * ms, 6119, "E|6100"),
            ]
        )
    if include_cold_startup_row:
        end_launch_ms = 1850 if include_flutter_raster_draw else 315
        events.extend(
            [
                (end_launch_ms * ms, 1000, "F|1000|launchingActivity#1|1"),
                (
                    (end_launch_ms + 1) * ms,
                    1000,
                    f"I|1000|launchingActivity#1:completed-cold:{TEST_PKG}",
                ),
            ]
        )
    # Post-Flutter-first-frame work (1880..2400 ms) that must be excluded
    events.extend(
        [
            (1880 * ms, 6100, "B|6100|PostFirstFrameBannerLoad"),
            (2400 * ms, 6100, "E|6100"),
        ]
    )
    t += _make_ftrace_print_bundle_packet(events)
    return bytes(t)


def _stage_bundle(tmp_path: Path, *, now_dt: datetime | None = None) -> dict[str, Any]:
    now = now_dt or datetime(2026, 12, 8, 7, 30, 0, tzinfo=UTC)
    now_epoch = now.timestamp()

    pkg_dir = tmp_path / "pkg"
    (pkg_dir / "sql").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        MODULE_ROOT / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl",
        pkg_dir / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl",
    )
    shutil.copy2(
        MODULE_ROOT / "TRACE_PROCESSOR_PROVENANCE.json",
        pkg_dir / "TRACE_PROCESSOR_PROVENANCE.json",
    )

    pb_bytes, _, cfg_meta = startup_trace_config.build_trace_config_bytes_and_text(package=TEST_PKG)
    cfg_path = tmp_path / "config.pb"
    cfg_path.write_bytes(pb_bytes)
    cfg_sha = cfg_meta["pb_sha256"]

    trace_bytes = _build_valid_flutter_cold_trace()
    out_dir = tmp_path / "export"
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "startup.pftrace"
    trace_path.write_bytes(trace_bytes)
    trace_sha = _sha256_bytes(trace_bytes)
    (out_dir / "startup.pftrace.sha256").write_text(
        f"{trace_sha}  startup.pftrace\n",
        encoding="utf-8",
    )

    t0 = (now - timedelta(seconds=25)).isoformat()
    t1 = (now - timedelta(seconds=24)).isoformat()
    t2 = (now - timedelta(seconds=23)).isoformat()
    t3 = (now - timedelta(seconds=21)).isoformat()
    t4 = (now - timedelta(seconds=15)).isoformat()
    t5 = (now - timedelta(seconds=14)).isoformat()

    manifest: dict[str, Any] = {
        "schema_version": "artemis.perfetto_startup_trace.v1",
        "operation": "perfetto_startup_trace",
        "recorded_at_utc": t5,
        "run_id": TEST_RUN_ID,
        "session_id": TEST_RUN_ID,
        "serial": TEST_SERIAL,
        "endpoint_identity": f"local:{TEST_SERIAL}",
        "package": TEST_PKG,
        "component": TEST_COMPONENT,
        "pins": {
            "runner_version": "1.0",
            "runner_sha": TEST_RUNNER_SHA,
            "case_pin": "sha256:" + ("e" * 64),
            "app_pin": TEST_APK_SHA256,
        },
        "config": {
            "path": str(cfg_path),
            "filename": cfg_path.name,
            "format": "pb",
            "size_bytes": len(pb_bytes),
            "sha256": cfg_sha,
        },
        "preflight": {
            "traced_state": "running",
            "traced_probes_state": "running",
            "perfetto_version": "Perfetto v59.1",
        },
        "lifecycle": {
            "capture_started_at_utc": t0,
            "capture_ready_at_utc": t1,
            "launch_started_at_utc": t2,
            "launch_completed_at_utc": t3,
            "capture_stopped_at_utc": t4,
            "exported_at_utc": t5,
        },
        "perfetto": {
            "device_trace_path": "/data/misc/perfetto-traces/artemis_run_01.pftrace",
            "command": [
                "-s",
                TEST_SERIAL,
                "shell",
                "perfetto",
                "-c",
                "-",
                "-o",
                "/data/misc/perfetto-traces/artemis_run_01.pftrace",
            ],
            "session_id": 1,
            "exit_code": 0,
            "stdout": "",
            "stderr": "Configured tracing session 1\n",
        },
        "launch": {
            "command": [
                "-s",
                TEST_SERIAL,
                "shell",
                "am",
                "start",
                "-W",
                "-S",
                "-n",
                TEST_COMPONENT,
            ],
            "started_at_utc": t2,
            "completed_at_utc": t3,
            "exit_code": 0,
            "timed_out": False,
            "stdout": (
                f"Stopping: {TEST_PKG}\n"
                f"Starting: Intent {{ cmp={TEST_COMPONENT} }}\n"
                "Status: ok\n"
                "LaunchState: COLD\n"
                f"Activity: {TEST_COMPONENT}\n"
                "TotalTime: 1750\n"
                "WaitTime: 1758\n"
                "Complete\n"
            ),
            "stderr": "",
            "total_time_ms": 1750,
            "post_launch_pid": 6100,
            "valid": True,
            "failure_reason": None,
        },
        "export": {
            "trace_filename": "startup.pftrace",
            "trace_sha256": trace_sha,
            "sha256_sidecar": "startup.pftrace.sha256",
            "size_bytes": len(trace_bytes),
        },
        "device_cleanup": {
            "device_trace_path": "/data/misc/perfetto-traces/artemis_run_01.pftrace",
            "removed": True,
            "verified_absent": True,
        },
        "assertions": [],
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
    manifest["report_sha256"] = _sha256_bytes(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )

    # Genuine DLP-1 `device-lease status` JSON schema (broker.py _view)
    lease_status: dict[str, Any] = {
        "lease_id": TEST_LEASE_ID,
        "holder": TEST_EXEC_AGENT_ID,
        "run_id": TEST_RUN_ID,
        "purpose": f"{TEST_ISSUE_KEY} startup trace capture",
        "started_at": now_epoch - 120.0,
        "expires_at": now_epoch + 1680.0,
        "ttl": 1800,
        "hard_deadline": now_epoch + 7080.0,
        "state": "active",
        "recovery_owner": None,
        "ops_issue": None,
        "devices": [
            {
                "device_id": TEST_SERIAL,
                "endpoint": TEST_SERIAL,
                "restricted": False,
                "space_epoch": None,
            }
        ],
        "binding": {
            "mode": "managed",
            "version": 1,
            "binding_id": "a" * 64,
            "agent_id": TEST_EXEC_AGENT_ID,
            "principal": TEST_EXEC_AGENT_ID,
            "task_id": TEST_RUN_ID,
            "issue_id": TEST_ISSUE_ID,
            "pid": 4242,
            "process_start": "123456",
            "boot_id": "boot-x99",
            "pid_namespace": "pid:[4026531836]",
            "run_id": TEST_RUN_ID,
        },
        "access_phase": "work",
        "startup": None,
        "grants": [
            {
                "device_id": TEST_SERIAL,
                "agent_id": TEST_EXEC_AGENT_ID,
                "issue_id": TEST_ISSUE_ID,
                "run_id": TEST_RUN_ID,
                "reference": TEST_WINDOW_ID,
                "granted_at": now_epoch - 120.0,
                "expires_at": now_epoch + 1680.0,
            }
        ],
    }

    # Genuine `"$MULTICA_CLI_PATH" issue runs <id> --active --output json` array
    active_runs: list[dict[str, Any]] = [
        {
            "id": TEST_RUN_ID,
            "issue_id": TEST_ISSUE_ID,
            "agent_id": TEST_EXEC_AGENT_ID,
            "status": "running",
            "started_at": (now - timedelta(seconds=180)).isoformat(),
            "completed_at": None,
        }
    ]

    # Structured admission & revocation authority schema (artemis.android_device_authority.v1)
    authority: dict[str, Any] = {
        "schema_version": "artemis.android_device_authority.v1",
        "producer": "android_device_squad_structured_authority",
        "observed_at_utc": (now - timedelta(seconds=10)).isoformat(),
        "issued_at_utc": (now - timedelta(seconds=120)).isoformat(),
        "authority_agent_id": TEST_SOL_AGENT_ID,
        "authority_agent": "x99-codex-sol",
        "status": "ADMITTED",
        "revoked": False,
        "revoked_at_utc": None,
        "mutation_scope": "ADMITTED",
        "android_log_scope": "NONE",
        "issue_id": TEST_ISSUE_ID,
        "issue_key": TEST_ISSUE_KEY,
        "serial": TEST_SERIAL,
        "executor_agent_id": TEST_EXEC_AGENT_ID,
        "executor_agent": TEST_EXEC_AGENT_NAME,
        "executor_run_id": TEST_RUN_ID,
        "window_id": TEST_WINDOW_ID,
        "lease_id": TEST_LEASE_ID,
        "window_start_utc": (now - timedelta(seconds=120)).isoformat(),
        "window_expires_utc": (now + timedelta(seconds=1680)).isoformat(),
    }

    # Verbatim CHE-11783 `artemis.apk_identity.v1` and pre/post `artemis.device_diagnostics.v1`
    lease_binding = {
        "handoff_present": True,
        "handoff_verified": True,
        "lease_id": TEST_LEASE_ID,
        "device_id": TEST_SERIAL,
        "issue_id": TEST_ISSUE_ID,
        "generation": 1,
        "phase": "work",
        "agent_id": TEST_EXEC_AGENT_ID,
        "lease_run_id": TEST_RUN_ID,
    }
    apk_identity: dict[str, Any] = {
        "schema_version": "artemis.apk_identity.v1",
        "operation": "installed_apk_identity",
        "recorded_at_utc": (now - timedelta(seconds=32)).isoformat(),
        "run_id": f"{TEST_RUN_ID}-identity",
        "session_id": TEST_RUN_ID,
        "serial": TEST_SERIAL,
        "endpoint_identity": f"local:{TEST_SERIAL}",
        "package": TEST_PKG,
        "lease_binding": lease_binding,
        "pins": {
            "runner_version": "1.0",
            "runner_sha": TEST_RUNNER_SHA,
            "case_pin": "sha256:" + ("e" * 64),
            "app_pin": TEST_APK_SHA256,
            "expected_base_sha256": TEST_APK_SHA256,
            "expected_signer_sha256": TEST_SIGNER_SHA256,
        },
        "installed": {
            "apk_count": 1,
            "base_sha256": TEST_APK_SHA256,
            "signer_sha256s": [TEST_SIGNER_SHA256],
            "version_code": 100,
            "version_name": "1.0.0",
        },
        "summary": {
            "status": "passed",
            "apk_count": 1,
            "unexpected_splits": False,
            "base_sha256_matched": True,
            "signer_matched": True,
        },
        "assertions": [],
        "test_summary": {"task_status": "completed", "passed": 2, "failed": 0},
    }
    apk_identity["report_sha256"] = _sha256_bytes(
        json.dumps(apk_identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )

    def _make_diag(recorded_iso: str, temp_c: float, bat_lvl: int) -> dict[str, Any]:
        diag: dict[str, Any] = {
            "schema_version": "artemis.device_diagnostics.v1",
            "operation": "read_only_device_diagnostics",
            "recorded_at_utc": recorded_iso,
            "run_id": f"{TEST_RUN_ID}-diagnostics",
            "session_id": TEST_RUN_ID,
            "serial": TEST_SERIAL,
            "endpoint_identity": f"local:{TEST_SERIAL}",
            "package": TEST_PKG,
            "lease_binding": lease_binding,
            "pins": {
                "runner_version": "1.0",
                "runner_sha": TEST_RUNNER_SHA,
                "case_pin": "sha256:" + ("e" * 64),
                "app_pin": TEST_APK_SHA256,
            },
            "mutated_device_state": False,
            "device": {
                "api_level": {"value": 29, "status": "ok"},
                "model": {"value": "RigPhone", "status": "ok"},
                "primary_abi": {"value": "arm64-v8a", "status": "ok"},
                "locale": {"value": "en-US", "status": "ok"},
            },
            "battery": {
                "level": {"value": bat_lvl, "status": "ok"},
                "scale": {"value": 100, "status": "ok"},
                "temperature_c": {"value": temp_c, "status": "ok"},
            },
            "thermal": {
                "thermal_status": {
                    "value": {"code": 0, "name": "NONE"},
                    "status": "ok",
                }
            },
            "display": {
                "wakefulness": {"value": "Awake", "status": "ok"},
                "screen_power_state": {"value": "ON", "status": "ok"},
            },
            "art_dexopt": {
                "package_installed": {"value": True, "status": "ok"},
                "compiler_filter": {"value": "speed-profile", "status": "ok"},
                "compilation_reason": {"value": "install", "status": "ok"},
            },
            "summary": {
                "status": "passed",
                "mandatory_device_identity_ok": True,
                "package_dexopt_ok": True,
            },
            "assertions": [],
            "test_summary": {"task_status": "completed", "passed": 2, "failed": 0},
        }
        diag["report_sha256"] = _sha256_bytes(
            json.dumps(diag, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        )
        return diag

    pre_diag = _make_diag((now - timedelta(seconds=30)).isoformat(), 31.0, 85)
    post_diag = _make_diag((now - timedelta(seconds=10)).isoformat(), 31.8, 84)
    device_evidence: dict[str, Any] = {
        "apk_identity": apk_identity,
        "pre_diagnostics": pre_diag,
        "post_diagnostics": post_diag,
    }

    manifest_path = out_dir / "perfetto_startup_trace.json"
    lease_path = tmp_path / "lease_status.json"
    runs_path = tmp_path / "active_runs.json"
    auth_path = tmp_path / "authority.json"
    dev_path = tmp_path / "device_evidence.json"

    for p, obj in (
        (manifest_path, manifest),
        (lease_path, lease_status),
        (runs_path, active_runs),
        (auth_path, authority),
        (dev_path, device_evidence),
    ):
        p.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        os.utime(p, (now_epoch - 5.0, now_epoch - 5.0))

    return {
        "now": now,
        "now_epoch": now_epoch,
        "pkg_dir": pkg_dir,
        "cfg_path": cfg_path,
        "cfg_sha": cfg_sha,
        "trace_path": trace_path,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "lease_path": lease_path,
        "lease_status": lease_status,
        "runs_path": runs_path,
        "active_runs": active_runs,
        "auth_path": auth_path,
        "authority": authority,
        "dev_path": dev_path,
        "device_evidence": device_evidence,
    }


def _make_sentinel_binary(path: Path, sentinel_file: Path) -> Path:
    path.write_text(
        f"#!/bin/sh\necho executed > {sentinel_file}\nexit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_f1_swapped_config_sql_or_trace_processor_fails_closed_before_execution(
    tmp_path: Path,
) -> None:
    ctx = _stage_bundle(tmp_path)
    sentinel = tmp_path / "tp_was_executed.sentinel"
    fake_tp = _make_sentinel_binary(ctx["pkg_dir"] / "trace_processor_shell", sentinel)

    # 1) Swapped trace_processor_shell binary must fail closed BEFORE execution
    rc_tp, rep_tp = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial=TEST_SERIAL,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=ctx["cfg_path"],
        export_receipt_path=ctx["manifest_path"],
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=ctx["auth_path"],
        device_state_json_path=ctx["dev_path"],
        trace_processor_bin=fake_tp,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_tp == 2
    assert not sentinel.exists(), "Swapped trace_processor_shell was executed before pin check!"
    assert any("UNTRUSTED_OR_MODIFIED_TRACE_PROCESSOR_PIN" in e for e in rep_tp["errors"])

    # 2) Swapped config .pb (even when manifest config.sha256 is updated to match swapped .pb!)
    swapped_pb, _, swapped_meta = startup_trace_config.build_trace_config_bytes_and_text(
        package=TEST_PKG,
        duration_ms=25000,
    )
    swapped_cfg_path = tmp_path / "swapped_config.pb"
    swapped_cfg_path.write_bytes(swapped_pb)
    tampered_manifest = copy.deepcopy(ctx["manifest"])
    tampered_manifest["config"]["sha256"] = swapped_meta["pb_sha256"]
    tampered_manifest["config"]["size_bytes"] = len(swapped_pb)
    del tampered_manifest["report_sha256"]
    tampered_manifest["report_sha256"] = _sha256_bytes(
        json.dumps(
            tampered_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )
    swapped_manifest_path = tmp_path / "export" / "swapped_manifest.json"
    swapped_manifest_path.write_text(json.dumps(tampered_manifest), encoding="utf-8")
    os.utime(swapped_manifest_path, (ctx["now_epoch"] - 2.0, ctx["now_epoch"] - 2.0))

    rc_cfg, rep_cfg = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial=TEST_SERIAL,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=swapped_cfg_path,
        export_receipt_path=swapped_manifest_path,
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=ctx["auth_path"],
        device_state_json_path=ctx["dev_path"],
        trace_processor_bin=fake_tp,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_cfg == 2
    assert not sentinel.exists()
    assert any("UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN" in e for e in rep_cfg["errors"])

    # 3) Swapped SQL template must fail closed BEFORE execution
    (ctx["pkg_dir"] / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl").write_text(
        "-- tampered sql template\nSELECT 1;\n",
        encoding="utf-8",
    )
    rc_sql, rep_sql = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial=TEST_SERIAL,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=ctx["cfg_path"],
        export_receipt_path=ctx["manifest_path"],
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=ctx["auth_path"],
        device_state_json_path=ctx["dev_path"],
        trace_processor_bin=fake_tp,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_sql == 2
    assert not sentinel.exists()
    assert any("UNTRUSTED_OR_MODIFIED_SQL_TEMPLATE_PIN" in e for e in rep_sql["errors"])


def test_f2_missing_state_access_phase_stale_age_binding_mismatch_and_revoked_authority(
    tmp_path: Path,
) -> None:
    ctx = _stage_bundle(tmp_path)

    # Verify zero prose keyword regex matching exists in validator source
    validator_src = (MODULE_ROOT / "startup_trace_validator.py").read_text(encoding="utf-8")
    assert "NON_POSITIVE_OR_WITHDRAWAL_RE" not in validator_src
    assert "POSITIVE_ADMISSION_RE" not in validator_src

    # 1) Missing `state` in lease JSON fails closed (was fail-open in v1!)
    lease_no_state = copy.deepcopy(ctx["lease_status"])
    del lease_no_state["state"]
    errs_no_state = startup_trace_validator.validate_dlp1_lease_snapshot(
        lease_no_state,
        snapshot_mtime=ctx["now_epoch"] - 2.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
    )
    assert any("LEASE_STATE_MISSING_OR_NOT_ACTIVE" in e for e in errs_no_state)

    # 2) Missing `access_phase` in lease JSON fails closed (was fail-open in v1!)
    lease_no_phase = copy.deepcopy(ctx["lease_status"])
    del lease_no_phase["access_phase"]
    errs_no_phase = startup_trace_validator.validate_dlp1_lease_snapshot(
        lease_no_phase,
        snapshot_mtime=ctx["now_epoch"] - 2.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
    )
    assert any("LEASE_ACCESS_PHASE_MISSING_OR_NOT_WORK" in e for e in errs_no_phase)

    # 3) Stale lease snapshot exceeding max_age against observed clock fails closed
    errs_stale = startup_trace_validator.validate_dlp1_lease_snapshot(
        ctx["lease_status"],
        snapshot_mtime=ctx["now_epoch"] - 600.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
    )
    assert any("STALE_LEASE_SNAPSHOT_EXCEEDS_MAX_AGE" in e for e in errs_stale)

    # 4) Mismatched window / issue / serial / executor fails closed
    for field_key, bad_val in (
        ("issue_id", "01a24a83-0000-7000-8000-000000000099"),
        ("serial", "9999999999999999"),
        ("executor_run_id", "01a25500-9999-7000-8000-000000000099"),
        ("window_id", "CHE-11395-WRONG-WIN"),
    ):
        bad_auth = copy.deepcopy(ctx["authority"])
        bad_auth[field_key] = bad_val
        auth_errs, _ = startup_trace_validator.validate_structured_authority(
            bad_auth,
            snapshot_mtime=ctx["now_epoch"] - 2.0,
            observed_now_epoch=ctx["now_epoch"],
            max_age_seconds=300.0,
            expected_issue_id=TEST_ISSUE_ID,
            expected_issue_key=TEST_ISSUE_KEY,
            expected_serial=TEST_SERIAL,
            expected_executor_agent_id=TEST_EXEC_AGENT_ID,
            expected_executor_run_id=TEST_RUN_ID,
            expected_window_id=TEST_WINDOW_ID,
            capture_start_epoch=ctx["now_epoch"] - 25.0,
            capture_end_epoch=ctx["now_epoch"] - 14.0,
        )
        assert auth_errs, f"Expected failure on mismatched authority field {field_key}"

    # 5) Revoked structured admission authority fails closed
    revoked_auth = copy.deepcopy(ctx["authority"])
    revoked_auth["status"] = "REVOKED"
    revoked_auth["revoked"] = True
    revoked_errs, _ = startup_trace_validator.validate_structured_authority(
        revoked_auth,
        snapshot_mtime=ctx["now_epoch"] - 2.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
    )
    assert any("AUTHORITY_REVOKED" in e or "AUTHORITY_NOT_ADMITTED" in e for e in revoked_errs)


def test_f3_missing_producers_fail_closed_as_blocked_without_handmade_json(
    tmp_path: Path,
) -> None:
    ctx = _stage_bundle(tmp_path)
    # Omitting authority_json_path or device_state_json_path must fail closed with BLOCKED
    rc, rep = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial=TEST_SERIAL,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=ctx["cfg_path"],
        export_receipt_path=ctx["manifest_path"],
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=None,
        device_state_json_path=None,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc == 2
    assert rep["verdict"] == "BLOCKED"
    assert any(
        "MISSING_PRODUCER_BLOCKED:structured_admission_authority" in e for e in rep["errors"]
    )
    assert any("MISSING_PRODUCER_BLOCKED:device_evidence" in e for e in rep["errors"])

    # Direct verbatim CHE-11783 files (apk_identity.json, pre/post device_diagnostics.json)
    apk_obj = ctx["device_evidence"]["apk_identity"]
    pre_obj = ctx["device_evidence"]["pre_diagnostics"]
    post_obj = ctx["device_evidence"]["post_diagnostics"]

    errs_direct = startup_trace_validator.validate_che11783_device_evidence(
        apk_identity_obj=apk_obj,
        pre_diag_obj=pre_obj,
        post_diag_obj=post_obj,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_serial=TEST_SERIAL,
        expected_package=TEST_PKG,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_lease_id=TEST_LEASE_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_stop_epoch=ctx["now_epoch"] - 15.0,
    )
    assert errs_direct == []

    # Dexopt compiler_filter drift across capture fails closed
    drifted_post = copy.deepcopy(post_obj)
    drifted_post["art_dexopt"]["compiler_filter"] = {"value": "everything", "status": "ok"}
    del drifted_post["report_sha256"]
    drifted_post["report_sha256"] = _sha256_bytes(
        json.dumps(drifted_post, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )
    errs_drift = startup_trace_validator.validate_che11783_device_evidence(
        apk_identity_obj=apk_obj,
        pre_diag_obj=pre_obj,
        post_diag_obj=drifted_post,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_serial=TEST_SERIAL,
        expected_package=TEST_PKG,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_lease_id=TEST_LEASE_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_stop_epoch=ctx["now_epoch"] - 15.0,
    )
    assert any("MATERIAL_DEVICE_STATE_DRIFT:compiler_filter_changed" in e for e in errs_drift)


def test_f4_and_f5_cold_proof_flutter_first_frame_and_disjoint_self_time_attribution(
    tmp_path: Path,
) -> None:
    tp_bin = _find_pinned_host_trace_processor()
    sql_tmpl = MODULE_ROOT / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl"
    rendered_sql, _ = startup_trace_parser.render_perfetto_sql(
        sql_tmpl,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        ui_framework="flutter",
    )
    assert "displayed_log_msg" not in rendered_sql
    assert "exclusive_dur_ns" in rendered_sql
    assert "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY" in rendered_sql
    assert "INVALID_MISSING_ANDROID_STARTUPS_COLD_PROOF" in rendered_sql

    # Deterministic parser verification of BLOCKED Flutter boundary & disjoint exclusive self-time
    blocked_csv = (
        ",".join(startup_trace_parser.EXPECTED_HEADER_1)
        + "\n"
        + '"BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY",0,0,"",6100,"com.dating.swipe.random.match.livestream","android_startups.ts",100000000,"NONE","NONE","[NULL]","[NULL]","[NULL]",1850000000,"[NULL]","[NULL]","[NULL]"\n\n'
        + ",".join(startup_trace_parser.EXPECTED_HEADER_2)
        + "\n"
    )
    rc_blk, payload_blk = startup_trace_parser.parse_perfetto_csv_output(
        blocked_csv,
        package=TEST_PKG,
        component=TEST_COMPONENT,
    )
    assert rc_blk == 2
    assert payload_blk["verdict"] == "BLOCKED"
    assert payload_blk["boundary_status"] == "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY"

    if tp_bin is not None:
        sql_path = tmp_path / "rendered.sql"
        sql_path.write_text(rendered_sql, encoding="utf-8")

        # 1) Missing android_startups cold row fails closed
        no_cold_trace = tmp_path / "no_cold.pftrace"
        no_cold_trace.write_bytes(
            _build_valid_flutter_cold_trace(
                include_flutter_raster_draw=True,
                include_cold_startup_row=False,
            )
        )
        tp_no_cold = subprocess.run(
            [str(tp_bin), "--no-ftrace-raw", "-q", str(sql_path), str(no_cold_trace)],
            capture_output=True,
            text=True,
            check=False,
        )
        rc_nc, p_nc = startup_trace_parser.parse_perfetto_csv_output(
            tp_no_cold.stdout,
            package=TEST_PKG,
            component=TEST_COMPONENT,
            tp_exit_code=tp_no_cold.returncode,
        )
        assert rc_nc == 2
        assert p_nc["boundary_status"] == "INVALID_MISSING_ANDROID_STARTUPS_COLD_PROOF"

        # 2) Native splash Choreographer#doFrame + DrawFrame WITHOUT Flutter 1.raster draw reports BLOCKED
        splash_only_trace = tmp_path / "splash_only.pftrace"
        splash_only_trace.write_bytes(
            _build_valid_flutter_cold_trace(
                include_flutter_raster_draw=False,
                include_cold_startup_row=True,
            )
        )
        tp_splash = subprocess.run(
            [str(tp_bin), "--no-ftrace-raw", "-q", str(sql_path), str(splash_only_trace)],
            capture_output=True,
            text=True,
            check=False,
        )
        rc_sp, p_sp = startup_trace_parser.parse_perfetto_csv_output(
            tp_splash.stdout,
            package=TEST_PKG,
            component=TEST_COMPONENT,
            tp_exit_code=tp_splash.returncode,
        )
        assert rc_sp == 2
        assert p_sp["verdict"] == "BLOCKED"
        assert p_sp["boundary_status"] == "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY"

        # 3) Full Flutter trace skips early 290..312 ms native splash frame AND computes disjoint exclusive self-time!
        full_trace = tmp_path / "valid_flutter.pftrace"
        full_trace.write_bytes(
            _build_valid_flutter_cold_trace(
                include_flutter_raster_draw=True,
                include_cold_startup_row=True,
            )
        )
        tp_ok = subprocess.run(
            [str(tp_bin), "--no-ftrace-raw", "-q", str(sql_path), str(full_trace)],
            capture_output=True,
            text=True,
            check=False,
        )
        rc_ok, p_ok = startup_trace_parser.parse_perfetto_csv_output(
            tp_ok.stdout,
            package=TEST_PKG,
            component=TEST_COMPONENT,
            tp_exit_code=tp_ok.returncode,
        )
        assert rc_ok == 0, p_ok
        assert p_ok["verdict"] == "VALID"
        # Window is 100 ms -> 1846 ms = 1746.0 ms (did NOT cut off at 305/312 ms native splash!)
        assert p_ok["pre_first_frame_window_ms"] == pytest.approx(1746.0, abs=1.0)

        # F5: Verify nested attribution uses exclusive self-time without double-counting parent+child!
        nested_by_name = {s["name"]: s for s in p_ok["top_nested_slices"]}
        assert nested_by_name["OkHttp.executeCall"]["exclusive_dur_ms"] == pytest.approx(880.0)
        assert nested_by_name["FirebaseRemoteConfig.fetchAndActivate"][
            "exclusive_dur_ms"
        ] == pytest.approx(30.0)
        assert p_ok["top_nested_slices"][0]["name"] == "OkHttp.executeCall"

        acct = p_ok["attribution_accounting"]
        assert acct["disjoint_self_time_verified"] is True
        assert acct["top_exclusive_total_ns"] <= acct["window_dur_ns"]
        assert acct["nested_exclusive_total_ns"] <= acct["window_dur_ns"]
        assert "displayed_log_msg" not in json.dumps(p_ok)

        # End-to-end validate_trace_export_bundle pass with real trace_processor_shell!
        ctx = _stage_bundle(tmp_path / "e2e")
        shutil.copy2(tp_bin, ctx["pkg_dir"] / "trace_processor_shell")
        (ctx["pkg_dir"] / "trace_processor_shell").chmod(0o555)
        rc_bundle, rep_bundle = startup_trace_validator.validate_trace_export_bundle(
            package_root=ctx["pkg_dir"],
            mode="production",
            issue_id=TEST_ISSUE_ID,
            issue_key=TEST_ISSUE_KEY,
            serial=TEST_SERIAL,
            package=TEST_PKG,
            component=TEST_COMPONENT,
            executor_agent_id=TEST_EXEC_AGENT_ID,
            executor_run_id=TEST_RUN_ID,
            window_id=TEST_WINDOW_ID,
            expected_apk_sha256=TEST_APK_SHA256,
            expected_signer_sha256=TEST_SIGNER_SHA256,
            expected_runner_sha=TEST_RUNNER_SHA,
            expected_config_sha256=ctx["cfg_sha"],
            trace_path=ctx["trace_path"],
            config_pb_path=ctx["cfg_path"],
            export_receipt_path=ctx["manifest_path"],
            lease_json_path=ctx["lease_path"],
            active_runs_json_path=ctx["runs_path"],
            authority_json_path=ctx["auth_path"],
            device_state_json_path=ctx["dev_path"],
            observed_now_epoch=ctx["now_epoch"],
        )
        assert rc_bundle == 0, rep_bundle
        assert rep_bundle["verdict"] == "VALID"


def test_f6_narrow_env_guard_allows_harness_vars_and_rejects_package_overrides(
    tmp_path: Path,
) -> None:
    tool_py = MODULE_ROOT / "startup_trace_tool.py"
    out_pb = tmp_path / "cfg.pb"
    out_pbtxt = tmp_path / "cfg.pbtxt"

    # Unrelated harness env vars like CLAUDE_AUTOCOMPACT_PCT_OVERRIDE MUST succeed
    clean_env = {
        k: v for k, v in os.environ.items() if not startup_trace_tool.is_forbidden_env_var(k)
    }
    clean_env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = "85"
    clean_env["UNRELATED_HARNESS_TIMEOUT_OVERRIDE"] = "120"
    ok_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(tool_py),
            "build-config",
            "--package",
            TEST_PKG,
            "--out-pb",
            str(out_pb),
            "--out-pbtxt",
            str(out_pbtxt),
        ],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr

    # Package-specific test/override controls MUST still fail closed (exit 2)
    for bad_key in (
        "ARTEMIS_STARTUP_TRACE_SELFTEST_MODE",
        "ARTEMIS_STARTUP_TRACE_OVERRIDE_PINS",
        "CHE11395_SELFTEST_MODE",
        "CHE11395_CAPTURE_EPOCH_OVERRIDE",
        "MULTICA_CLI_BIN",
    ):
        bad_env = dict(clean_env)
        bad_env[bad_key] = "1"
        bad_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(tool_py),
                "build-config",
                "--package",
                TEST_PKG,
                "--out-pb",
                str(out_pb),
                "--out-pbtxt",
                str(out_pbtxt),
            ],
            capture_output=True,
            text=True,
            env=bad_env,
            check=False,
        )
        assert bad_proc.returncode == 2, f"Expected exit 2 for {bad_key}"
        assert bad_key in bad_proc.stderr


def test_f7_default_config_excludes_android_log_and_scan_all_processes_on_start() -> None:
    pb_bytes, pbtxt, meta = startup_trace_config.build_trace_config_bytes_and_text(package=TEST_PKG)
    assert "android.log" not in pbtxt
    assert "LID_DEFAULT" not in pbtxt
    assert "LID_EVENTS" not in pbtxt
    assert "LID_SYSTEM" not in pbtxt
    assert "scan_all_processes_on_start" not in pbtxt
    assert "record_thread_names: true" in pbtxt
    assert meta["data_sources"] == ["linux.ftrace", "linux.process_stats"]
    assert meta["scan_all_processes_on_start"] is False
    assert b"android.log" not in pb_bytes

    decoded = startup_trace_config.verify_trace_config_pb_bytes(
        pb_bytes,
        expected_package=TEST_PKG,
    )
    assert decoded["data_sources"] == ["linux.ftrace", "linux.process_stats"]
    assert decoded["scan_all_processes_on_start"] is False

    # Injecting android.log into wire protobuf must be rejected by verify_trace_config_pb_bytes
    ds_log = _f_bytes(1, "android.log") + _f_varint(2, 1)
    tampered_pb = pb_bytes + _f_bytes(2, _f_bytes(1, ds_log))
    with pytest.raises(startup_trace_config.TraceConfigError, match="android.log"):
        startup_trace_config.verify_trace_config_pb_bytes(
            tampered_pb,
            expected_package=TEST_PKG,
        )

    # Injecting scan_all_processes_on_start=1 into process_stats_config must also be rejected
    proc_scan = _f_varint(2, 1) + _f_varint(3, 1)
    ds_proc_scan = _f_bytes(1, "linux.process_stats") + _f_varint(2, 1) + _f_bytes(103, proc_scan)
    buf0 = _f_varint(1, 65536) + _f_varint(4, 2)
    buf1 = _f_varint(1, 8192) + _f_varint(4, 2)
    ftrace_cfg = _f_bytes(1, "sched/sched_switch") + _f_bytes(2, "am") + _f_bytes(3, TEST_PKG)
    ds_ft = _f_bytes(1, "linux.ftrace") + _f_varint(2, 0) + _f_bytes(100, ftrace_cfg)
    scan_pb = (
        _f_bytes(1, buf0)
        + _f_bytes(1, buf1)
        + _f_bytes(2, _f_bytes(1, ds_ft))
        + _f_bytes(2, _f_bytes(1, ds_proc_scan))
        + _f_varint(3, 20000)
    )
    with pytest.raises(startup_trace_config.TraceConfigError, match="scan_all_processes_on_start"):
        startup_trace_config.verify_trace_config_pb_bytes(
            scan_pb,
            expected_package=TEST_PKG,
        )


def test_restricted_serial_500c592_synthetic_guard_inventory_and_symlink_rejection(
    tmp_path: Path,
) -> None:
    ctx = _stage_bundle(tmp_path)

    # 1) Symlinked trace_processor_shell must fail closed before execution
    target_bin = tmp_path / "dummy_tp"
    target_bin.write_bytes(b"not-a-real-tp")
    sym_tp = ctx["pkg_dir"] / "trace_processor_shell"
    sym_tp.symlink_to(target_bin)
    errs_sym, _ = startup_trace_validator.verify_trace_processor_binary(sym_tp)
    assert any("symlink_forbidden" in e for e in errs_sym)
    sym_tp.unlink()

    # 2) Restricted guest phone 500c592 unconditionally rejected
    rc_rest, rep_rest = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial="500c592",
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=ctx["cfg_path"],
        export_receipt_path=ctx["manifest_path"],
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=ctx["auth_path"],
        device_state_json_path=ctx["dev_path"],
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_rest == 2
    assert any("RESTRICTED_SERIAL_FORBIDDEN:500c592" in e for e in rep_rest["errors"])

    # 3) Synthetic marker in production fails closed; fixture-self-test stamps non-eligible
    syn_auth = copy.deepcopy(ctx["authority"])
    syn_auth["synthetic"] = True
    syn_auth["evidence_origin"] = "host_synthetic_fixture"
    syn_auth_path = tmp_path / "syn_auth.json"
    syn_auth_path.write_text(json.dumps(syn_auth), encoding="utf-8")
    os.utime(syn_auth_path, (ctx["now_epoch"] - 2.0, ctx["now_epoch"] - 2.0))

    rc_syn, rep_syn = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="production",
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        serial=TEST_SERIAL,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_config_sha256=ctx["cfg_sha"],
        trace_path=ctx["trace_path"],
        config_pb_path=ctx["cfg_path"],
        export_receipt_path=ctx["manifest_path"],
        lease_json_path=ctx["lease_path"],
        active_runs_json_path=ctx["runs_path"],
        authority_json_path=syn_auth_path,
        device_state_json_path=ctx["dev_path"],
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_syn == 2
    assert "SYNTHETIC_EVIDENCE_FORBIDDEN_IN_PRODUCTION" in rep_syn["errors"]
    assert rep_syn["production_qualification_eligible"] is False

    # 4) DLP-1 `device-lease inventory` cross-check
    valid_inv = {
        "admission_available": True,
        "devices": [
            {
                "device_id": TEST_SERIAL,
                "aliases": [TEST_SERIAL],
                "pool": "rig",
                "model": "RigPhone",
                "api": 29,
                "restricted": False,
                "eligible": True,
                "reason": None,
                "claimed": False,
                "lease": {
                    "lease_id": TEST_LEASE_ID,
                    "state": "active",
                    "holder": TEST_EXEC_AGENT_ID,
                    "run_id": TEST_RUN_ID,
                    "expires_at": ctx["now_epoch"] + 1680.0,
                },
            }
        ],
    }
    inv_ok_errs = startup_trace_validator.validate_dlp1_lease_snapshot(
        ctx["lease_status"],
        snapshot_mtime=ctx["now_epoch"] - 2.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
        inventory_obj=valid_inv,
        inventory_mtime=ctx["now_epoch"] - 2.0,
    )
    assert inv_ok_errs == []

    bad_inv = copy.deepcopy(valid_inv)
    bad_inv["admission_available"] = False
    inv_bad_errs = startup_trace_validator.validate_dlp1_lease_snapshot(
        ctx["lease_status"],
        snapshot_mtime=ctx["now_epoch"] - 2.0,
        observed_now_epoch=ctx["now_epoch"],
        max_age_seconds=300.0,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        capture_start_epoch=ctx["now_epoch"] - 25.0,
        capture_end_epoch=ctx["now_epoch"] - 14.0,
        inventory_obj=bad_inv,
        inventory_mtime=ctx["now_epoch"] - 2.0,
    )
    assert "INVENTORY_ADMISSION_NOT_AVAILABLE" in inv_bad_errs
