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
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE_ROOT = REPO_ROOT / "artemis" / "runtime" / "startup_trace_validation"

try:
    from artemis.runtime.startup_trace_validation import (
        startup_trace_config,
        startup_trace_parser,
        startup_trace_tool,
        startup_trace_validator,
    )
except ModuleNotFoundError as _imp_exc:
    if _imp_exc.name and _imp_exc.name.startswith("artemis.runtime.startup_trace_validation"):
        raise
    for _pkg_name, _pkg_dir in (
        ("artemis", REPO_ROOT / "artemis"),
        ("artemis.runtime", REPO_ROOT / "artemis" / "runtime"),
    ):
        if _pkg_name not in sys.modules:
            _spec = importlib.machinery.ModuleSpec(_pkg_name, loader=None, is_package=True)
            _spec.submodule_search_locations = [str(_pkg_dir)]
            _mod = importlib.util.module_from_spec(_spec)
            sys.modules[_pkg_name] = _mod
    from artemis.runtime.startup_trace_validation import (
        startup_trace_config,
        startup_trace_parser,
        startup_trace_tool,
        startup_trace_validator,
    )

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
        Path("/mnt/ssd2/multica-artifacts/che-11395-startup-trace-v2-r3/trace_processor_shell"),
        Path("/mnt/ssd2/multica-artifacts/che-11395-startup-trace-v2-r2/trace_processor_shell"),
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

        # Supplied authority JSON file is rejected in production (never self-authorizing)
        rc_sup, rep_sup = startup_trace_validator.validate_trace_export_bundle(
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
        assert rc_sup == 2
        assert "SUPPLIED_AUTHORITY_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION" in rep_sup["errors"]

        # Fixture-self-test mode passes and stamps production_qualification_eligible=False
        rc_bundle, rep_bundle = startup_trace_validator.validate_trace_export_bundle(
            package_root=ctx["pkg_dir"],
            mode="fixture-self-test",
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
        assert rep_bundle["production_qualification_eligible"] is False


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


def _make_valid_che11395_device_admission_body(
    *,
    now: datetime,
    cfg_sha: str,
    op_readback_sha: str,
) -> dict[str, Any]:
    return {
        "schema_version": "che11395.device_admission.v1",
        "state": "granted",
        "workspace_id": "f2b734e0-b6de-4414-8a27-a2f69b0ef843",
        "issue_id": TEST_ISSUE_ID,
        "issue_key": TEST_ISSUE_KEY,
        "host": "congvc-X99",
        "canonical_device_id": TEST_SERIAL,
        "endpoint": TEST_SERIAL,
        "executor_agent_id": TEST_EXEC_AGENT_ID,
        "executor_run_id": TEST_RUN_ID,
        "purpose": "CHE-11395 baseline cold-start Perfetto trace capture and export validation",
        "allowed_operations": [
            "apk_identity",
            "device_diagnostics",
            "perfetto_startup_trace",
            "validate_export",
        ],
        "window_id": TEST_WINDOW_ID,
        "operator_id": "congvc-x99-operator",
        "not_before": (now - timedelta(seconds=120)).isoformat(),
        "expires_at": (now + timedelta(seconds=1680)).isoformat(),
        "claim_reference": "CHE-11395-CLAIM-02",
        "lease_id": TEST_LEASE_ID,
        "standing_approval": {
            "policy_issue_key": "CHE-9610",
            "dm_source_id": "01a20ddf-4deb-7e62-8494-9f286b0f8aaf",
            "scope": "waives_per_issue_window_card_only",
        },
        "operator_readback": {
            "producer": "dlp1.operator_window_readback.v1",
            "receipt_ref": "operator-window-receipt://CHE-11395-WIN-02/readback-01",
            "sha256": op_readback_sha,
        },
        "pins": {
            "runner_sha": TEST_RUNNER_SHA,
            "testcase_sha256": "e" * 64,
            "apk_sha256": TEST_APK_SHA256,
            "signer_sha256": TEST_SIGNER_SHA256,
            "config_pb_sha256": cfg_sha,
        },
        "gate_receipts": {
            "qualification_ref": "01a24000-1111-7000-8000-000000000011",
            "che387_ref": "CHE-387",
            "independent_review_refs": ["01a2548d-531a-77f9-a2ad-34e1993d40e1"],
            "human_final_review_ref": "01a25499-2222-7000-8000-000000000022",
        },
    }


def test_sol_addendum_che11395_device_admission_v1_live_collector_5s_freshness_and_blocked_gaps(
    tmp_path: Path,
) -> None:
    from artemis.runtime.startup_trace_validation import startup_trace_authority

    ctx = _stage_bundle(tmp_path)
    now: datetime = ctx["now"]
    now_ep: float = ctx["now_epoch"]
    root_id = "01a25510-aaaa-7000-8000-000000000010"

    op_window_payload = {
        "schema_version": "dlp1.operator_window_readback.v1",
        "observed_at_utc": (now - timedelta(seconds=1)).isoformat(),
        "window_id": TEST_WINDOW_ID,
        "operator_id": "congvc-x99-operator",
        "state": "active",
        "revoked": False,
        "issue_id": TEST_ISSUE_ID,
        "canonical_device_id": TEST_SERIAL,
        "endpoint": TEST_SERIAL,
        "claim_reference": "CHE-11395-CLAIM-02",
        "lease_id": TEST_LEASE_ID,
        "not_before": (now - timedelta(seconds=120)).isoformat(),
        "expires_at": (now + timedelta(seconds=1680)).isoformat(),
    }
    op_window_bytes = json.dumps(op_window_payload, sort_keys=True, indent=2).encode("utf-8")
    op_window_sha = _sha256_bytes(op_window_bytes)
    op_window_path = tmp_path / "operator_window_readback.json"
    op_window_path.write_bytes(op_window_bytes)

    body_obj = _make_valid_che11395_device_admission_body(
        now=now,
        cfg_sha=ctx["cfg_sha"],
        op_readback_sha=op_window_sha,
    )
    body_text = json.dumps(body_obj, indent=2, sort_keys=True)
    body_sha = _sha256_bytes(body_text.encode("utf-8"))

    # 1) Duplicate JSON keys MUST fail closed (cannot smuggle state=revoked then state=granted!)
    dup_json = body_text[:-2] + ',\n  "state": "revoked",\n  "state": "granted"\n}'
    with pytest.raises(startup_trace_authority.AdmissionAuthorityError, match="DUPLICATE_JSON_KEY"):
        startup_trace_authority.parse_strict_single_json_object(dup_json)

    # Helper to simulate live CLI invokes (`multica` + `device-lease status`)
    def _make_fake_cli(
        *,
        comment_items: list[dict[str, Any]],
        active_runs: list[dict[str, Any]],
        lease_status: dict[str, Any],
        runs_observed_iso: str | None = None,
        step_mono_deltas_ns: list[int] | None = None,
        step_utc_deltas_s: list[float] | None = None,
    ):
        obs_iso = runs_observed_iso or (now - timedelta(seconds=1)).isoformat()
        mono_state = [1_000_000_000_000]
        utc_state = [now_ep - 1.5]
        m_deltas = list(step_mono_deltas_ns or [100_000_000] * 12)
        u_deltas = list(step_utc_deltas_s or [0.1] * 12)

        def _clock() -> tuple[float, int]:
            dm = m_deltas.pop(0) if m_deltas else 50_000_000
            du = u_deltas.pop(0) if u_deltas else 0.05
            mono_state[0] += dm
            utc_state[0] += du
            return utc_state[0], mono_state[0]

        def _runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            assert "--summary" not in argv and "--compact" not in argv
            if argv[1:] == ["--version"]:
                return subprocess.CompletedProcess(
                    argv, 0, "multica 0.14.1 (commit: 48aa4df)\n", ""
                )
            if argv[1:4] == ["issue", "comment", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps(comment_items), "")
            if argv[1:4] == ["issue", "runs", TEST_ISSUE_ID]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps(active_runs), f"Observed at {obs_iso}.\n"
                )
            if argv[1] == "status":
                return subprocess.CompletedProcess(argv, 0, json.dumps(lease_status), "")
            raise AssertionError(f"Unexpected argv: {argv}")

        return _runner, _clock

    valid_root_comment = {
        "id": root_id,
        "issue_id": TEST_ISSUE_ID,
        "parent_id": None,
        "author_type": "agent",
        "author_id": TEST_SOL_AGENT_ID,
        "revision": 1,
        "type": "comment",
        "created_at": (now - timedelta(seconds=115)).isoformat(),
        "updated_at": (now - timedelta(seconds=115)).isoformat(),
        "content": body_text,
    }
    valid_runs = [
        {
            "id": TEST_RUN_ID,
            "workspace_id": "f2b734e0-b6de-4414-8a27-a2f69b0ef843",
            "issue_id": TEST_ISSUE_ID,
            "agent_id": TEST_EXEC_AGENT_ID,
            "status": "running",
            "started_at": (now - timedelta(seconds=180)).isoformat(),
            "completed_at": None,
        }
    ]

    # 2) Verified BLOCKED gap #1: missing authenticated operator-window exporter fails closed as BLOCKED
    runner_ok, clock_ok = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_no_op, receipt_no_op = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=None,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        runner_fn=runner_ok,
        clock_fn=clock_ok,
    )
    assert rc_no_op == 2
    assert receipt_no_op["verdict"] == "BLOCKED"
    assert any(
        "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter" in e
        for e in receipt_no_op["errors"]
    )
    assert receipt_no_op["broker_grants_limitation_noted"] is True

    # 3) Full valid live collection + operator readback within <= 5s succeeds
    runner_ok2, clock_ok2 = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_good, receipt_good = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=runner_ok2,
        clock_fn=clock_ok2,
    )
    assert rc_good == 0, receipt_good["errors"]
    assert receipt_good["verdict"] == "VALID"

    # 4) Wrong author (even with identical body!) fails closed
    wrong_author_comment = {**valid_root_comment, "author_id": TEST_EXEC_AGENT_ID}
    r_wa, c_wa = _make_fake_cli(
        comment_items=[wrong_author_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_wa, rec_wa = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_wa,
        clock_fn=c_wa,
    )
    assert rc_wa == 2 and any("ADMISSION_AUTHOR_NOT_SOL" in e for e in rec_wa["errors"])

    # 5) Edited record (revision != 1, even if body still says state="granted") fails closed
    edited_comment = {**valid_root_comment, "revision": 2}
    r_ed, c_ed = _make_fake_cli(
        comment_items=[edited_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_ed, rec_ed = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_ed,
        clock_fn=c_ed,
    )
    assert rc_ed == 2 and any("ADMISSION_REVISION_NOT_ONE" in e for e in rec_ed["errors"])

    # 6) Any reply in the dedicated authority thread closes the thread and fails closed
    reply_item = {
        "id": "01a25510-bbbb-7000-8000-000000000011",
        "issue_id": TEST_ISSUE_ID,
        "parent_id": root_id,
        "author_type": "agent",
        "author_id": TEST_SOL_AGENT_ID,
        "revision": 1,
        "type": "comment",
        "content": "hold",
    }
    r_rep, c_rep = _make_fake_cli(
        comment_items=[valid_root_comment, reply_item],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_rep, rec_rep = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_rep,
        clock_fn=c_rep,
    )
    assert rc_rep == 2 and any("ADMISSION_THREAD_CLOSED_BY_REPLY" in e for e in rec_rep["errors"])

    # 7) Freshness > 5s, future-dated observation, and backward monotonic clock all fail closed
    r_slow, c_slow = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
        step_mono_deltas_ns=[0, 6_000_000_000, 100_000_000, 100_000_000, 100_000_000, 100_000_000],
    )
    rc_slow, rec_slow = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_slow,
        clock_fn=c_slow,
    )
    assert rc_slow == 2 and any("AUTHORITY_COLLECTION_EXCEEDED_5S" in e for e in rec_slow["errors"])

    r_back, c_back = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
        step_mono_deltas_ns=[0, -50_000_000, 100_000_000, 100_000_000, 100_000_000, 100_000_000],
    )
    rc_back, rec_back = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_back,
        clock_fn=c_back,
    )
    assert rc_back == 2 and any("CLOCK_MOVED_BACKWARD" in e for e in rec_back["errors"])

    r_fut, c_fut = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
        runs_observed_iso=(now + timedelta(seconds=30)).isoformat(),
    )
    rc_fut, rec_fut = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_fut,
        clock_fn=c_fut,
    )
    assert rc_fut == 2 and any("SOURCE_OBSERVATION_IN_FUTURE" in e for e in rec_fut["errors"])

    # 8) Verified BLOCKED gap #2 & mid-run revocation between operations:
    # Manifest without runner `structured_authority_checks` fails closed as BLOCKED;
    # Manifest where post-export live re-fetch sees revision 2 / revoked fails closed as MID_RUN_AUTHORITY_REVOKED.
    gap_errs = startup_trace_authority.verify_runner_per_operation_authority_checks(
        export_manifest=ctx["manifest"],
        expected_admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        expected_lease_id=TEST_LEASE_ID,
        expected_executor_run_id=TEST_RUN_ID,
        post_export_authority_receipt=receipt_good,
    )
    assert any(
        "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook" in e
        for e in gap_errs
    )

    hooked_manifest = copy.deepcopy(ctx["manifest"])
    hooked_manifest["structured_authority_checks"] = [
        {
            "operation": stage,
            "admission_root_id": root_id,
            "admission_body_sha256": body_sha,
            "admission_revision": 1,
            "admission_state": "granted",
            "reply_count": 0,
            "lease_id": TEST_LEASE_ID,
            "lease_state": "active",
            "lease_access_phase": "work",
            "executor_run_id": TEST_RUN_ID,
            "collection_duration_ms": 180.0,
            "checked_at_utc": (now - timedelta(seconds=26 - idx)).isoformat(),
            "verified": True,
        }
        for idx, stage in enumerate(
            (
                "preflight",
                "perfetto_start",
                "am_start_launch",
                "perfetto_stop_pull",
                "device_cleanup",
            )
        )
    ]
    # Terra P1: In default production mode, fabricated `structured_authority_checks` on an unverified
    # runner SHA MUST be rejected and keep production BLOCKED!
    prod_hook_errs = startup_trace_authority.verify_runner_per_operation_authority_checks(
        export_manifest=hooked_manifest,
        expected_admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        expected_lease_id=TEST_LEASE_ID,
        expected_executor_run_id=TEST_RUN_ID,
        post_export_authority_receipt=receipt_good,
    )
    assert any(
        "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook" in e
        for e in prod_hook_errs
    )
    assert any("UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES" in e for e in prod_hook_errs)

    # Structural contract checks pass ONLY in explicit fixture-self-test mode (never production-eligible)
    assert (
        startup_trace_authority.verify_runner_per_operation_authority_checks(
            export_manifest=hooked_manifest,
            expected_admission_root_id=root_id,
            expected_admission_body_sha256=body_sha,
            expected_lease_id=TEST_LEASE_ID,
            expected_executor_run_id=TEST_RUN_ID,
            post_export_authority_receipt=receipt_good,
            mode="fixture-self-test",
        )
        == []
    )

    # Simulate mid-run revocation before post-export re-fetch (revision changed 1 -> 2 / revoked)
    mid_revoked_errs = startup_trace_authority.verify_runner_per_operation_authority_checks(
        export_manifest=hooked_manifest,
        expected_admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        expected_lease_id=TEST_LEASE_ID,
        expected_executor_run_id=TEST_RUN_ID,
        post_export_authority_receipt=rec_ed,
        mode="fixture-self-test",
    )
    assert any("MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS" in e for e in mid_revoked_errs)

    # 9) Deleted root, wildcard allowed_operations, copied pool ref in operator_readback,
    #    stale >5s source observation, inactive executor run, and expired window (despite broker grants[])
    r_del, c_del = _make_fake_cli(
        comment_items=[],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
    )
    rc_del, rec_del = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_del,
        clock_fn=c_del,
    )
    assert rc_del == 2 and "ADMISSION_ROOT_MISSING_OR_DELETED" in rec_del["errors"]

    wildcard_body = copy.deepcopy(body_obj)
    wildcard_body["allowed_operations"] = ["*"]
    wildcard_errs = startup_trace_authority.validate_device_admission_record(
        wildcard_body,
        point_of_use_utc_epoch=now_ep,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        expected_lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
    )
    assert any("ADMISSION_WILDCARD_OPERATION_FORBIDDEN" in e for e in wildcard_errs)

    pool_ref_body = copy.deepcopy(body_obj)
    pool_ref_body["operator_readback"]["receipt_ref"] = "CHE-9610"
    pool_ref_errs = startup_trace_authority.validate_device_admission_record(
        pool_ref_body,
        point_of_use_utc_epoch=now_ep,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        expected_lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
    )
    assert "ADMISSION_OPERATOR_READBACK_POOL_REF_INSUFFICIENT" in pool_ref_errs

    expired_win_body = copy.deepcopy(body_obj)
    expired_win_body["expires_at"] = (now - timedelta(seconds=30)).isoformat()
    expired_win_errs = startup_trace_authority.validate_device_admission_record(
        expired_win_body,
        point_of_use_utc_epoch=now_ep,
        expected_issue_id=TEST_ISSUE_ID,
        expected_issue_key=TEST_ISSUE_KEY,
        expected_serial=TEST_SERIAL,
        expected_executor_agent_id=TEST_EXEC_AGENT_ID,
        expected_executor_run_id=TEST_RUN_ID,
        expected_window_id=TEST_WINDOW_ID,
        expected_lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
    )
    assert "ADMISSION_WINDOW_EXPIRED" in expired_win_errs

    r_stale_obs, c_stale_obs = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=valid_runs,
        lease_status=ctx["lease_status"],
        runs_observed_iso=(now - timedelta(seconds=12)).isoformat(),
    )
    rc_so, rec_so = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_stale_obs,
        clock_fn=c_stale_obs,
    )
    assert rc_so == 2 and any("SOURCE_OBSERVATION_STALE_GT_5S" in e for e in rec_so["errors"])

    r_inact, c_inact = _make_fake_cli(
        comment_items=[valid_root_comment],
        active_runs=[],
        lease_status=ctx["lease_status"],
    )
    rc_in, rec_in = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_inact,
        clock_fn=c_inact,
    )
    assert rc_in == 2 and "ACTIVE_RUN_MISSING_OR_MISMATCH" in rec_in["errors"]

    rc_no_cli, rec_no_cli = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        multica_cli_path="",
        device_lease_bin_path="",
    )
    assert rc_no_cli == 2 and any("MULTICA_CLI_UNAVAILABLE" in e for e in rec_no_cli["errors"])

    # 10) Production validate_trace_export_bundle end-to-end with live CLI authority re-fetch + per-op hook!
    tp_bin = _find_pinned_host_trace_processor()
    if tp_bin is not None:
        shutil.copy2(tp_bin, ctx["pkg_dir"] / "trace_processor_shell")
        (ctx["pkg_dir"] / "trace_processor_shell").chmod(0o555)
        del hooked_manifest["report_sha256"]
        hooked_manifest["report_sha256"] = _sha256_bytes(
            json.dumps(
                hooked_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        hooked_manifest_path = tmp_path / "export" / "hooked_manifest.json"
        hooked_manifest_path.write_text(json.dumps(hooked_manifest, indent=2), encoding="utf-8")
        os.utime(hooked_manifest_path, (now_ep - 2.0, now_ep - 2.0))

        r_prod, c_prod = _make_fake_cli(
            comment_items=[valid_root_comment],
            active_runs=valid_runs,
            lease_status=ctx["lease_status"],
        )
        adm_receipt_out = tmp_path / "live_admission_receipt.json"
        rc_prod, rep_prod = startup_trace_validator.validate_trace_export_bundle(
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
            export_receipt_path=hooked_manifest_path,
            admission_root_id=root_id,
            expected_admission_body_sha256=body_sha,
            lease_id=TEST_LEASE_ID,
            operator_window_json_path=op_window_path,
            admission_receipt_out_path=adm_receipt_out,
            authority_multica_cli_path="/usr/bin/true",
            authority_device_lease_bin_path="/usr/bin/true",
            authority_runner_fn=r_prod,
            authority_clock_fn=c_prod,
            device_state_json_path=ctx["dev_path"],
            observed_now_epoch=now_ep,
        )
        # Terra P1: Production validate_trace_export_bundle MUST reject fabricated
        # structured_authority_checks and stay BLOCKED (`production_qualification_eligible == False`)!
        assert rc_prod == 2
        assert rep_prod["verdict"] == "BLOCKED"
        assert rep_prod["production_qualification_eligible"] is False
        assert any(
            "UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES" in e for e in rep_prod["errors"]
        )
        assert any(
            "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook" in e
            for e in rep_prod["errors"]
        )
        assert adm_receipt_out.is_file()


def test_terra_p1_reproducer_and_sonnet_c1_c3_closed_wire_allowlist(
    tmp_path: Path,
) -> None:
    from artemis.runtime.startup_trace_validation import startup_trace_authority

    ctx = _stage_bundle(tmp_path)
    root_id = "01a25510-aaaa-7000-8000-000000000010"
    body_sha = "a" * 64

    # 1) Terra's exact reproducer from 01a254d7-4870-7188-9a17-cf2cb7f791af:
    #    fabricated entries with `checked_at_utc="2020-01-01T00:00:00Z"` and
    #    `post_export_authority_receipt={"verdict":"VALID"}` MUST fail closed in BOTH
    #    production mode AND fixture-self-test mode!
    terra_fab_manifest = copy.deepcopy(ctx["manifest"])
    terra_fab_manifest["structured_authority_checks"] = [
        {
            "operation": stage,
            "admission_root_id": root_id,
            "admission_body_sha256": body_sha,
            "admission_revision": 1,
            "admission_state": "granted",
            "reply_count": 0,
            "lease_id": TEST_LEASE_ID,
            "lease_state": "active",
            "lease_access_phase": "work",
            "executor_run_id": TEST_RUN_ID,
            "collection_duration_ms": 1,
            "checked_at_utc": "2020-01-01T00:00:00Z",
            "verified": True,
        }
        for stage in startup_trace_authority.REQUIRED_RUNNER_AUTHORITY_STAGES
    ]
    errs_terra_prod = startup_trace_authority.verify_runner_per_operation_authority_checks(
        export_manifest=terra_fab_manifest,
        expected_admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        expected_lease_id=TEST_LEASE_ID,
        expected_executor_run_id=TEST_RUN_ID,
        post_export_authority_receipt={"verdict": "VALID"},
    )
    assert any(
        "MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook" in e
        for e in errs_terra_prod
    )
    assert any(
        "UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES" in e for e in errs_terra_prod
    )
    assert any(
        "RUNNER_AUTHORITY_HOOK_TIMESTAMP_OUTSIDE_CAPTURE_BOUNDS" in e for e in errs_terra_prod
    )

    errs_terra_fixture = startup_trace_authority.verify_runner_per_operation_authority_checks(
        export_manifest=terra_fab_manifest,
        expected_admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        expected_lease_id=TEST_LEASE_ID,
        expected_executor_run_id=TEST_RUN_ID,
        post_export_authority_receipt={"verdict": "VALID"},
        mode="fixture-self-test",
    )
    assert any(
        "RUNNER_AUTHORITY_HOOK_TIMESTAMP_OUTSIDE_CAPTURE_BOUNDS" in e for e in errs_terra_fixture
    )

    # 2) Sonnet C1 (01a254e8-e2a0-715e-a0a7-e88f173312ea): closed wire-level allow-list in
    #    `verify_trace_config_pb_bytes` rejects extra ftrace events (`print`, `binder_transaction`),
    #    extra atrace categories (`pm`, `network`, `webview`), unknown top-level fields, and
    #    unknown data-source fields!
    pb_bytes, _, _ = startup_trace_config.build_trace_config_bytes_and_text(package=TEST_PKG)

    # 2a) Unknown top-level field (field 99)
    with pytest.raises(startup_trace_config.TraceConfigError, match="Unknown|field"):
        startup_trace_config.verify_trace_config_pb_bytes(
            pb_bytes + _f_varint(99, 1),
            expected_package=TEST_PKG,
        )

    # 2b) Extra ftrace events (`ftrace/print`, `binder/binder_transaction`)
    buf0 = _f_varint(1, 65536) + _f_varint(4, 2)
    buf1 = _f_varint(1, 8192) + _f_varint(4, 2)
    extra_ftrace_cfg = bytearray()
    for ev in (*startup_trace_config.FTRACE_EVENTS, "ftrace/print", "binder/binder_transaction"):
        extra_ftrace_cfg += _f_bytes(1, ev)
    for cat in startup_trace_config.ATRACE_CATEGORIES:
        extra_ftrace_cfg += _f_bytes(2, cat)
    extra_ftrace_cfg += _f_bytes(3, TEST_PKG)
    ds_extra_ft = (
        _f_bytes(1, "linux.ftrace") + _f_varint(2, 0) + _f_bytes(100, bytes(extra_ftrace_cfg))
    )
    ds_proc_ok = (
        _f_bytes(1, "linux.process_stats") + _f_varint(2, 1) + _f_bytes(103, _f_varint(3, 1))
    )
    pb_extra_ft = (
        _f_bytes(1, buf0)
        + _f_bytes(1, buf1)
        + _f_bytes(2, _f_bytes(1, ds_extra_ft))
        + _f_bytes(2, _f_bytes(1, ds_proc_ok))
        + _f_varint(3, 20000)
    )
    with pytest.raises(startup_trace_config.TraceConfigError, match="ftrace_events"):
        startup_trace_config.verify_trace_config_pb_bytes(pb_extra_ft, expected_package=TEST_PKG)

    # 2c) Extra atrace categories (`pm`, `network`, `webview`)
    extra_atrace_cfg = bytearray()
    for ev in startup_trace_config.FTRACE_EVENTS:
        extra_atrace_cfg += _f_bytes(1, ev)
    for cat in (*startup_trace_config.ATRACE_CATEGORIES, "pm", "network", "webview"):
        extra_atrace_cfg += _f_bytes(2, cat)
    extra_atrace_cfg += _f_bytes(3, TEST_PKG)
    ds_extra_at = (
        _f_bytes(1, "linux.ftrace") + _f_varint(2, 0) + _f_bytes(100, bytes(extra_atrace_cfg))
    )
    pb_extra_at = (
        _f_bytes(1, buf0)
        + _f_bytes(1, buf1)
        + _f_bytes(2, _f_bytes(1, ds_extra_at))
        + _f_bytes(2, _f_bytes(1, ds_proc_ok))
        + _f_varint(3, 20000)
    )
    with pytest.raises(startup_trace_config.TraceConfigError, match="atrace_categories"):
        startup_trace_config.verify_trace_config_pb_bytes(pb_extra_at, expected_package=TEST_PKG)

    # 2d) Unknown DataSourceConfig field (field 108)
    ok_ftrace_cfg = bytearray()
    for ev in startup_trace_config.FTRACE_EVENTS:
        ok_ftrace_cfg += _f_bytes(1, ev)
    for cat in startup_trace_config.ATRACE_CATEGORIES:
        ok_ftrace_cfg += _f_bytes(2, cat)
    ok_ftrace_cfg += _f_bytes(3, TEST_PKG)
    ds_unknown_sub = (
        _f_bytes(1, "linux.ftrace")
        + _f_varint(2, 0)
        + _f_bytes(100, bytes(ok_ftrace_cfg))
        + _f_bytes(108, b"smuggled")
    )
    pb_unknown_sub = (
        _f_bytes(1, buf0)
        + _f_bytes(1, buf1)
        + _f_bytes(2, _f_bytes(1, ds_unknown_sub))
        + _f_bytes(2, _f_bytes(1, ds_proc_ok))
        + _f_varint(3, 20000)
    )
    with pytest.raises(startup_trace_config.TraceConfigError, match="Unknown|field"):
        startup_trace_config.verify_trace_config_pb_bytes(pb_unknown_sub, expected_package=TEST_PKG)

    # 3) Sonnet C3: default production mode in collect_and_verify_live_authority ALSO rejects
    #    caller-supplied operator_window_json_path!
    rc_op_prod, rec_op_prod = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=ctx["auth_path"],
        multica_cli_path="",
        device_lease_bin_path="",
    )
    assert rc_op_prod == 2
    assert (
        "SUPPLIED_OPERATOR_WINDOW_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION" in rec_op_prod["errors"]
    )
    assert any(
        "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter" in e
        for e in rec_op_prod["errors"]
    )


@pytest.mark.parametrize("force_ci_fallback", [False, True])
def test_c1_validate_export_rejects_extra_events_categories_and_unknown_fields_before_trace_processor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    force_ci_fallback: bool,
) -> None:
    """Verify Sol C1 disposition on the actual `validate-export` path before trace_processor_shell runs.

    Even when `--expected-config-sha256` and the export manifest's `config.sha256` match the
    crafted `.pb` (so SHA-256 pinning alone does NOT reject it) and the real pinned Perfetto v59.1
    `trace_processor_shell` binary is present, `validate-export` (both Python entry point and CLI)
    must reject extra ftrace events (`print`, `ftrace/print`, `binder_transaction`,
    `binder/binder_transaction`), extra atrace categories (`pm`, `network`, `webview`), and unknown
    top-level or data-source protobuf fields BEFORE executing `trace_processor_shell`, while
    accepting the deterministic pinned default config.
    """
    ctx = _stage_bundle(tmp_path)
    host_tp = None if force_ci_fallback else _find_pinned_host_trace_processor()
    real_tp = ctx["pkg_dir"] / "trace_processor_shell"
    if host_tp is not None:
        shutil.copy2(host_tp, real_tp)
        real_tp.chmod(0o555)
    else:
        valid_csv = (
            ",".join(startup_trace_parser.EXPECTED_HEADER_1)
            + "\n"
            + f'"VALID",0,0,"",6100,"{TEST_PKG}","android_startups.ts",100000000,"FLUTTER_RASTER_FIRST_FRAME","GPURasterizer::Draw",1846000000,1846000000,1846000000,1850000000,1746.000,0.000,4.000\n\n'
            + ",".join(startup_trace_parser.EXPECTED_HEADER_2)
            + "\n"
            + '"exclusive_all_depths",12,11,"OkHttp.executeCall",2,615000000,880000000,880000000,880.000,880000000,880.000\n'
            + '"root_depth_0",10,"[NULL]","MethodChannel#RemoteConfig.fetchAndActivate",0,580000000,950000000,950000000,950.000,40000000,40.000\n'
        )
        csv_fixture = tmp_path / "stub_valid.csv"
        csv_fixture.write_text(valid_csv, encoding="utf-8")
        real_tp.write_text(f"#!/bin/sh\ncat {csv_fixture}\nexit 0\n", encoding="utf-8")
        real_tp.chmod(0o555)
        tp_bytes = real_tp.read_bytes()
        tp_sha = _sha256_bytes(tp_bytes)
        prov_path = ctx["pkg_dir"] / "TRACE_PROCESSOR_PROVENANCE.json"
        prov_obj = json.loads(prov_path.read_text(encoding="utf-8"))
        prov_obj["sha256"] = tp_sha
        prov_obj["size_bytes"] = len(tp_bytes)
        prov_path.write_text(json.dumps(prov_obj, indent=2) + "\n", encoding="utf-8")
        monkeypatch.setattr(startup_trace_validator, "PINNED_TRACE_PROCESSOR_SHA256", tp_sha)
        monkeypatch.setattr(
            startup_trace_validator, "PINNED_TRACE_PROCESSOR_SIZE_BYTES", len(tp_bytes)
        )
        monkeypatch.setattr(
            startup_trace_validator,
            "PINNED_PROVENANCE_JSON_SHA256",
            _sha256_bytes(prov_path.read_bytes()),
        )
    assert real_tp.is_file()

    tp_invocations: list[list[str]] = []
    real_subprocess_run = subprocess.run

    def _spy_subprocess_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd = args[0] if args else kwargs.get("args", [])
        if isinstance(cmd, (list, tuple)) and cmd and "trace_processor_shell" in str(cmd[0]):
            tp_invocations.append([str(part) for part in cmd])
        return real_subprocess_run(*args, **kwargs)

    monkeypatch.setattr(startup_trace_validator.subprocess, "run", _spy_subprocess_run)

    # 1) Deterministic pinned default config remains accepted on the actual validate-export path
    rc_default_fix, rep_default_fix = startup_trace_validator.validate_trace_export_bundle(
        package_root=ctx["pkg_dir"],
        mode="fixture-self-test",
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
        trace_processor_bin=real_tp,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_default_fix == 0, rep_default_fix["errors"]
    assert rep_default_fix["verdict"] == "VALID"
    assert rep_default_fix["pins_verified_clean"] is True
    assert rep_default_fix["trace_processor_executed"] is True
    assert len(tp_invocations) == 1

    # Also verify pinned default config passes pin/wire check on `--mode production` validate-export
    tp_invocations.clear()
    rc_default_prod, rep_default_prod = startup_trace_validator.validate_trace_export_bundle(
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
        device_state_json_path=ctx["dev_path"],
        trace_processor_bin=real_tp,
        observed_now_epoch=ctx["now_epoch"],
    )
    assert rc_default_prod == 2  # Still BLOCKED on live authority producers in production
    assert rep_default_prod["pins_verified_clean"] is True
    assert not any(
        "UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN" in err for err in rep_default_prod["errors"]
    )

    # Construct the 6 closed-allowlist violation payloads
    pb_default, _, _ = startup_trace_config.build_trace_config_bytes_and_text(package=TEST_PKG)
    buf0 = _f_varint(1, 65536) + _f_varint(4, 2)
    buf1 = _f_varint(1, 8192) + _f_varint(4, 2)
    ds_proc_ok = (
        _f_bytes(1, "linux.process_stats") + _f_varint(2, 1) + _f_bytes(103, _f_varint(3, 1))
    )

    def _build_custom_pb(
        *,
        ftrace_events: tuple[str, ...] = startup_trace_config.FTRACE_EVENTS,
        atrace_categories: tuple[str, ...] = startup_trace_config.ATRACE_CATEGORIES,
        extra_buf0_bytes: bytes = b"",
        extra_ft_sub_bytes: bytes = b"",
        extra_ps_sub_bytes: bytes = b"",
        extra_ds_outer_bytes: bytes = b"",
        extra_ds_cfg_bytes: bytes = b"",
        extra_top_bytes: bytes = b"",
    ) -> bytes:
        ft_sub = bytearray()
        for ev in ftrace_events:
            ft_sub += _f_bytes(1, ev)
        for cat in atrace_categories:
            ft_sub += _f_bytes(2, cat)
        ft_sub += _f_bytes(3, TEST_PKG)
        ft_sub += extra_ft_sub_bytes
        ds_ft_cfg = (
            _f_bytes(1, "linux.ftrace")
            + _f_varint(2, 0)
            + _f_bytes(100, bytes(ft_sub))
            + extra_ds_cfg_bytes
        )
        ds_ft_outer = _f_bytes(1, ds_ft_cfg) + extra_ds_outer_bytes
        ds_ps_cfg = (
            _f_bytes(1, "linux.process_stats")
            + _f_varint(2, 1)
            + _f_bytes(103, _f_varint(3, 1) + extra_ps_sub_bytes)
        )
        return (
            _f_bytes(1, buf0 + extra_buf0_bytes)
            + _f_bytes(1, buf1)
            + _f_bytes(2, ds_ft_outer)
            + _f_bytes(2, _f_bytes(1, ds_ps_cfg))
            + _f_varint(3, 20000)
            + extra_top_bytes
        )

    invalid_cases: list[tuple[str, bytes, str]] = [
        (
            "extra_ftrace_bare_names",
            _build_custom_pb(
                ftrace_events=(*startup_trace_config.FTRACE_EVENTS, "print", "binder_transaction")
            ),
            "ftrace_events",
        ),
        (
            "extra_ftrace_qualified_names",
            _build_custom_pb(
                ftrace_events=(
                    *startup_trace_config.FTRACE_EVENTS,
                    "ftrace/print",
                    "binder/binder_transaction",
                )
            ),
            "ftrace_events",
        ),
        (
            "extra_atrace_categories",
            _build_custom_pb(
                atrace_categories=(
                    *startup_trace_config.ATRACE_CATEGORIES,
                    "pm",
                    "network",
                    "webview",
                )
            ),
            "atrace_categories",
        ),
        (
            "unknown_top_level_field",
            pb_default + _f_varint(99, 1),
            "top-level field 99",
        ),
        (
            "unknown_buffer_config_field",
            _build_custom_pb(extra_buf0_bytes=_f_varint(9, 1)),
            "BufferConfig field 9",
        ),
        (
            "unknown_datasource_outer_field",
            _build_custom_pb(extra_ds_outer_bytes=_f_varint(99, 1)),
            "DataSource field 99",
        ),
        (
            "unknown_datasource_config_field",
            _build_custom_pb(extra_ds_cfg_bytes=_f_bytes(108, b"smuggled")),
            "DataSourceConfig field 108",
        ),
        (
            "unknown_ftrace_config_field",
            _build_custom_pb(extra_ft_sub_bytes=_f_varint(4, 1)),
            "FtraceConfig field 4",
        ),
        (
            "unknown_process_stats_config_field",
            _build_custom_pb(extra_ps_sub_bytes=_f_varint(9, 1)),
            "ProcessStatsConfig field 9",
        ),
    ]

    tool_script = MODULE_ROOT / "startup_trace_tool.py"
    clean_cli_env = {
        k: v for k, v in os.environ.items() if not startup_trace_tool.is_forbidden_env_var(k)
    }

    for case_name, bad_pb, expected_detail in invalid_cases:
        bad_sha = _sha256_bytes(bad_pb)
        bad_cfg_path = tmp_path / f"{case_name}.pb"
        bad_cfg_path.write_bytes(bad_pb)

        # Update manifest config sha256/size and canonical report_sha256 so SHA pins match bad_pb!
        case_manifest = copy.deepcopy(ctx["manifest"])
        case_manifest.pop("report_sha256", None)
        case_manifest["config"]["path"] = str(bad_cfg_path)
        case_manifest["config"]["filename"] = bad_cfg_path.name
        case_manifest["config"]["size_bytes"] = len(bad_pb)
        case_manifest["config"]["sha256"] = bad_sha
        case_manifest["report_sha256"] = _sha256_bytes(
            json.dumps(
                case_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        case_manifest_path = tmp_path / "export" / f"{case_name}_manifest.json"
        case_manifest_path.write_text(json.dumps(case_manifest), encoding="utf-8")
        os.utime(case_manifest_path, (ctx["now_epoch"] - 2.0, ctx["now_epoch"] - 2.0))

        # 2a) Validate via validate_trace_export_bundle in BOTH fixture-self-test and production
        for mode in ("fixture-self-test", "production"):
            tp_invocations.clear()
            rc_case, rep_case = startup_trace_validator.validate_trace_export_bundle(
                package_root=ctx["pkg_dir"],
                mode=mode,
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
                expected_config_sha256=bad_sha,
                trace_path=ctx["trace_path"],
                config_pb_path=bad_cfg_path,
                export_receipt_path=case_manifest_path,
                lease_json_path=ctx["lease_path"],
                active_runs_json_path=ctx["runs_path"],
                authority_json_path=ctx["auth_path"] if mode == "fixture-self-test" else None,
                device_state_json_path=ctx["dev_path"],
                trace_processor_bin=real_tp,
                observed_now_epoch=ctx["now_epoch"],
            )
            assert rc_case == 2, f"{case_name} ({mode}) was not rejected"
            assert rep_case["verdict"] == "BLOCKED"
            assert rep_case["pins_verified_clean"] is False
            assert rep_case["trace_processor_executed"] is False
            assert tp_invocations == [], (
                f"trace_processor_shell executed on invalid wire config {case_name} ({mode})"
            )
            assert not any(f"{bad_sha}!=" in err for err in rep_case["errors"])
            assert any(
                "UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN:wire_policy:" in err and expected_detail in err
                for err in rep_case["errors"]
            ), f"{case_name} ({mode}) errors={rep_case['errors']}"

        # 2b) Validate via actual CLI `startup_trace_tool.py validate-export --mode production`
        cli_proc = real_subprocess_run(
            [
                sys.executable,
                "-B",
                str(tool_script),
                "validate-export",
                "--mode",
                "production",
                "--issue-id",
                TEST_ISSUE_ID,
                "--issue-key",
                TEST_ISSUE_KEY,
                "--serial",
                TEST_SERIAL,
                "--package",
                TEST_PKG,
                "--component",
                TEST_COMPONENT,
                "--executor-agent-id",
                TEST_EXEC_AGENT_ID,
                "--executor-run-id",
                TEST_RUN_ID,
                "--window-id",
                TEST_WINDOW_ID,
                "--expected-apk-sha256",
                TEST_APK_SHA256,
                "--expected-signer-sha256",
                TEST_SIGNER_SHA256,
                "--expected-runner-sha",
                TEST_RUNNER_SHA,
                "--expected-config-sha256",
                bad_sha,
                "--trace",
                str(ctx["trace_path"]),
                "--config-pb",
                str(bad_cfg_path),
                "--export-receipt",
                str(case_manifest_path),
                "--device-state-json",
                str(ctx["dev_path"]),
                "--trace-processor-bin",
                str(real_tp),
            ],
            capture_output=True,
            text=True,
            env=clean_cli_env,
            timeout=30.0,
            check=False,
        )
        assert cli_proc.returncode == 2, f"CLI accepted {case_name}: {cli_proc.stdout}"
        cli_rep = json.loads(cli_proc.stdout)
        assert cli_rep["verdict"] == "BLOCKED"
        assert cli_rep["pins_verified_clean"] is False
        assert cli_rep["trace_processor_executed"] is False
        assert any(
            "UNTRUSTED_OR_SWAPPED_CONFIG_PB_PIN:wire_policy:" in err and expected_detail in err
            for err in cli_rep["errors"]
        ), f"CLI {case_name} errors={cli_rep['errors']}"


def test_d2_observed_at_missing_and_lease_capture_bounds_in_fixture_self_test(
    tmp_path: Path,
) -> None:
    """Verify Sonnet D2 (`01a25536-3070-7bca-bb44-8afada29c1fe`) C3 error codes in fixture-self-test mode.

    Covers:
    1) `MULTICA_ACTIVE_RUNS_MISSING_OBSERVED_AT_TIMESTAMP` when `multica issue runs --active`
       exits 0 with valid JSON stdout and no `"Observed at <RFC3339>."` stderr timestamp.
    2) `LEASE_EXPIRED_BEFORE_CAPTURE_END` when `expires_at > t_end_utc` at point of use while
       `expires_at < capture_end_epoch`.
    3) `LEASE_STARTED_AFTER_CAPTURE_START` when `started_at <= t_end_utc` at point of use while
       `started_at > capture_start_epoch`.
    """
    from artemis.runtime.startup_trace_validation import startup_trace_authority

    ctx = _stage_bundle(tmp_path)
    now: datetime = ctx["now"]
    now_ep: float = ctx["now_epoch"]
    root_id = "01a25520-bbbb-7000-8000-000000000020"

    op_window_obj: dict[str, Any] = {
        "schema_version": "dlp1.operator_window_readback.v1",
        "observed_at_utc": (now - timedelta(seconds=1)).isoformat(),
        "window_id": TEST_WINDOW_ID,
        "operator_id": "congvc-x99-operator",
        "state": "active",
        "revoked": False,
        "issue_id": TEST_ISSUE_ID,
        "canonical_device_id": TEST_SERIAL,
        "endpoint": TEST_SERIAL,
        "claim_reference": "CHE-11395-CLAIM-02",
        "lease_id": TEST_LEASE_ID,
        "not_before": (now - timedelta(seconds=120)).isoformat(),
        "expires_at": (now + timedelta(seconds=1680)).isoformat(),
    }
    op_window_bytes = json.dumps(op_window_obj, indent=2, sort_keys=True).encode("utf-8")
    op_window_sha = _sha256_bytes(op_window_bytes)
    op_window_path = tmp_path / "d2_operator_window.json"
    op_window_path.write_bytes(op_window_bytes)
    os.utime(op_window_path, (now_ep - 1.0, now_ep - 1.0))

    admission_body_obj = _make_valid_che11395_device_admission_body(
        now=now,
        cfg_sha=ctx["cfg_sha"],
        op_readback_sha=op_window_sha,
    )
    body_text = json.dumps(admission_body_obj, indent=2, sort_keys=True)
    body_sha = _sha256_bytes(body_text.encode("utf-8"))

    valid_root_comment = {
        "id": root_id,
        "issue_id": TEST_ISSUE_ID,
        "parent_id": None,
        "author_type": "agent",
        "author_id": TEST_SOL_AGENT_ID,
        "revision": 1,
        "type": "comment",
        "created_at": (now - timedelta(seconds=115)).isoformat(),
        "updated_at": (now - timedelta(seconds=115)).isoformat(),
        "content": body_text,
    }
    valid_runs = [
        {
            "id": TEST_RUN_ID,
            "workspace_id": "f2b734e0-b6de-4414-8a27-a2f69b0ef843",
            "issue_id": TEST_ISSUE_ID,
            "agent_id": TEST_EXEC_AGENT_ID,
            "status": "running",
            "started_at": (now - timedelta(seconds=180)).isoformat(),
            "completed_at": None,
        }
    ]

    def _make_d2_cli(*, lease_status: dict[str, Any], runs_stderr: str):
        mono_state = [1_000_000_000_000]
        utc_state = [now_ep - 1.0]

        def _clock() -> tuple[float, int]:
            mono_state[0] += 50_000_000
            utc_state[0] += 0.05
            return utc_state[0], mono_state[0]

        def _runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
            if argv[1:] == ["--version"]:
                return subprocess.CompletedProcess(
                    argv, 0, "multica 0.14.1 (commit: 48aa4df)\n", ""
                )
            if argv[1:4] == ["issue", "comment", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps([valid_root_comment]), "")
            if argv[1:4] == ["issue", "runs", TEST_ISSUE_ID]:
                return subprocess.CompletedProcess(argv, 0, json.dumps(valid_runs), runs_stderr)
            if argv[1] == "status":
                return subprocess.CompletedProcess(argv, 0, json.dumps(lease_status), "")
            raise AssertionError(f"Unexpected argv: {argv}")

        return _runner, _clock

    # Baseline sanity in fixture-self-test mode passes
    r_ok, c_ok = _make_d2_cli(
        lease_status=ctx["lease_status"],
        runs_stderr=f"Observed at {(now - timedelta(seconds=1)).isoformat()}.\n",
    )
    rc_base, rec_base = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        capture_start_epoch=now_ep - 25.0,
        capture_end_epoch=now_ep - 14.0,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_ok,
        clock_fn=c_ok,
    )
    assert rc_base == 0, rec_base["errors"]

    # D2-1) Missing `"Observed at <RFC3339>."` on `multica issue runs --active` stderr
    r_no_obs, c_no_obs = _make_d2_cli(lease_status=ctx["lease_status"], runs_stderr="")
    rc_no_obs, rec_no_obs = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        capture_start_epoch=now_ep - 25.0,
        capture_end_epoch=now_ep - 14.0,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_no_obs,
        clock_fn=c_no_obs,
    )
    assert rc_no_obs == 2
    assert rec_no_obs["verdict"] == "BLOCKED"
    assert "MULTICA_ACTIVE_RUNS_MISSING_OBSERVED_AT_TIMESTAMP" in rec_no_obs["errors"]

    # D2-2) `LEASE_EXPIRED_BEFORE_CAPTURE_END` (`t_end_utc < expires_at < capture_end_epoch`)
    lease_short_exp = copy.deepcopy(ctx["lease_status"])
    lease_short_exp["expires_at"] = now_ep + 1.0
    r_exp, c_exp = _make_d2_cli(
        lease_status=lease_short_exp,
        runs_stderr=f"Observed at {(now - timedelta(seconds=1)).isoformat()}.\n",
    )
    rc_exp, rec_exp = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        capture_start_epoch=now_ep - 25.0,
        capture_end_epoch=now_ep + 3.0,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_exp,
        clock_fn=c_exp,
    )
    assert rc_exp == 2
    assert rec_exp["verdict"] == "BLOCKED"
    assert "LEASE_EXPIRED_BEFORE_CAPTURE_END" in rec_exp["errors"]

    # D2-3) `LEASE_STARTED_AFTER_CAPTURE_START` (`capture_start_epoch < started_at <= t_end_utc`)
    lease_late_start = copy.deepcopy(ctx["lease_status"])
    lease_late_start["started_at"] = now_ep - 5.0
    r_late, c_late = _make_d2_cli(
        lease_status=lease_late_start,
        runs_stderr=f"Observed at {(now - timedelta(seconds=1)).isoformat()}.\n",
    )
    rc_late, rec_late = startup_trace_authority.collect_and_verify_live_authority(
        issue_id=TEST_ISSUE_ID,
        issue_key=TEST_ISSUE_KEY,
        admission_root_id=root_id,
        expected_admission_body_sha256=body_sha,
        serial=TEST_SERIAL,
        executor_agent_id=TEST_EXEC_AGENT_ID,
        executor_run_id=TEST_RUN_ID,
        window_id=TEST_WINDOW_ID,
        lease_id=TEST_LEASE_ID,
        required_operation="validate_export",
        expected_runner_sha=TEST_RUNNER_SHA,
        expected_apk_sha256=TEST_APK_SHA256,
        expected_signer_sha256=TEST_SIGNER_SHA256,
        expected_config_sha256=ctx["cfg_sha"],
        operator_window_json_path=op_window_path,
        capture_start_epoch=now_ep - 25.0,
        capture_end_epoch=now_ep - 14.0,
        multica_cli_path="/usr/bin/true",
        device_lease_bin_path="/usr/bin/true",
        mode="fixture-self-test",
        runner_fn=r_late,
        clock_fn=c_late,
    )
    assert rc_late == 2
    assert rec_late["verdict"] == "BLOCKED"
    assert "LEASE_STARTED_AFTER_CAPTURE_START" in rec_late["errors"]


def _run_rendered_sql_via_sqlite3(
    rendered_sql: str,
    *,
    ui_slices: list[tuple[str, int, int]],
    raster_slices: list[tuple[str, int, int]],
    ui_sched_slices: list[tuple[int, int]] | None = None,
    startup_end_ms: int = 315,
) -> tuple[int, dict[str, Any]]:
    """Execute rendered PerfettoSQL Statements 1 & 2 via stdlib sqlite3 (runs in CI without host binary)."""
    import csv
    import io
    import sqlite3

    ms = 1_000_000
    sql_body = "\n".join(
        line
        for line in rendered_sql.splitlines()
        if not line.strip().startswith("INCLUDE PERFETTO MODULE ")
        and not line.strip().startswith("--")
    )
    stmts: list[str] = []
    acc: list[str] = []
    for line in sql_body.splitlines():
        acc.append(line)
        candidate = "\n".join(acc)
        if sqlite3.complete_statement(candidate) and candidate.strip():
            stmts.append(candidate.strip())
            acc = []
    assert len(stmts) == 2, f"Expected 2 SQL statements, got {len(stmts)}"

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE stats (name TEXT, severity TEXT, value INTEGER);
        CREATE TABLE process (upid INTEGER PRIMARY KEY, pid INTEGER, name TEXT);
        CREATE TABLE thread (utid INTEGER PRIMARY KEY, tid INTEGER, name TEXT, upid INTEGER, is_main_thread INTEGER);
        CREATE TABLE thread_track (id INTEGER PRIMARY KEY, utid INTEGER);
        CREATE TABLE android_startups (startup_id INTEGER, package TEXT, ts INTEGER, ts_end INTEGER, startup_type TEXT);
        CREATE TABLE slice (id INTEGER PRIMARY KEY, track_id INTEGER, ts INTEGER, dur INTEGER, name TEXT, depth INTEGER, parent_id INTEGER);
        CREATE TABLE sched_slice (id INTEGER PRIMARY KEY, utid INTEGER, ts INTEGER, dur INTEGER);
        """
    )
    conn.execute("INSERT INTO process VALUES (1, 6100, ?)", (TEST_PKG,))
    conn.executemany(
        "INSERT INTO thread VALUES (?, ?, ?, 1, ?)",
        [
            (1, 6100, TEST_PKG, 1),
            (2, 6118, "1.ui", 0),
            (3, 6119, "1.raster", 0),
            (4, 6125, "RenderThread", 0),
        ],
    )
    conn.executemany(
        "INSERT INTO thread_track VALUES (?, ?)",
        [(10, 1), (20, 2), (30, 3), (40, 4)],
    )
    conn.execute(
        "INSERT INTO android_startups VALUES (1, ?, ?, ?, 'cold')",
        (TEST_PKG, 100 * ms, startup_end_ms * ms),
    )
    # Main-thread lifecycle + early native splash (290..312 ms) + 3-level nested startup work (580..1530 ms)
    base_slices = [
        (1, 10, 120 * ms, 100 * ms, "bindApplication", 0, None),
        (2, 10, 130 * ms, 75 * ms, "ContentProvider#FirebaseInitProvider", 1, 1),
        (3, 10, 225 * ms, 60 * ms, "activityStart", 0, None),
        (4, 10, 230 * ms, 50 * ms, "GeneratedPluginRegistrant.registerWith", 1, 3),
        (5, 10, 290 * ms, 15 * ms, "Choreographer#doFrame 101", 0, None),
        (6, 10, 294 * ms, 8 * ms, "draw", 1, 5),
        (7, 40, 300 * ms, 12 * ms, "DrawFrame", 0, None),
        (8, 10, 580 * ms, 950 * ms, "MethodChannel#RemoteConfig.fetchAndActivate", 0, None),
        (9, 10, 600 * ms, 910 * ms, "FirebaseRemoteConfig.fetchAndActivate", 1, 8),
        (10, 10, 615 * ms, 880 * ms, "OkHttp.executeCall", 2, 9),
    ]
    next_id = 100
    for name, start_ms, end_ms in ui_slices:
        base_slices.append((next_id, 20, start_ms * ms, (end_ms - start_ms) * ms, name, 0, None))
        next_id += 1
    for name, start_ms, end_ms in raster_slices:
        base_slices.append((next_id, 30, start_ms * ms, (end_ms - start_ms) * ms, name, 0, None))
        next_id += 1
    conn.executemany("INSERT INTO slice VALUES (?, ?, ?, ?, ?, ?, ?)", base_slices)
    for idx, (start_ms, end_ms) in enumerate(ui_sched_slices or [], start=1):
        conn.execute(
            "INSERT INTO sched_slice VALUES (?, 2, ?, ?)",
            (idx, start_ms * ms, (end_ms - start_ms) * ms),
        )

    csv_blocks: list[str] = []
    for stmt in stmts:
        cur = conn.execute(stmt)
        headers = [d[0] for d in cur.description]
        rows = cur.fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(headers)
        for row in rows:
            writer.writerow(["[NULL]" if v is None else v for v in row])
        csv_blocks.append(buf.getvalue().rstrip("\n"))
    conn.close()

    csv_text = "\n\n".join(csv_blocks) + "\n"
    return startup_trace_parser.parse_perfetto_csv_output(
        csv_text,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        tp_exit_code=0,
    )


def test_terra_p1_flutter_first_frame_requires_proven_ui_and_raster_flutter_frame_slices(
    tmp_path: Path,
) -> None:
    """Verify Terra P1 (`01a2562c-9011-77f7-b9c0-5d64a70fac52`): unproven UI/buffer slices never pass as Flutter first frame.

    Covers both real Perfetto `trace_processor_shell` `.pftrace` execution (when host binary is present)
    and unconditional stdlib `sqlite3` execution of the rendered SQL template (active in CI containers):
    1) Terra's exact reproducer: splash-only trace + `UnrelatedInitialization` on `1.ui` + `queueBuffer`
       on `1.raster` must fail closed as `BLOCKED` (`BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY`), never
       truncating the window at the native splash (`205.0 ms`).
    2) Unproven UI slice (`UnrelatedInitialization`) or `sched_slice`-only wakeup on `1.ui` +
       `GPURasterizer::Draw` on `1.raster` must fail closed as `BLOCKED`.
    3) Proven UI slice (`VsyncProcessCallback`) on `1.ui` + generic buffer/EGL slice (`queueBuffer`,
       `BLASTBufferQueue`, `eglSwapBuffers`) or setup slice (`GPURasterizer::Setup`) on `1.raster`
       must fail closed as `BLOCKED`.
    4) Out-of-order raster draw starting before UI frame slice must fail closed as `BLOCKED`.
    5) Early unproven `VsyncProcessCallback` + `GPURasterizer::Setup`/`queueBuffer` at native splash
       followed by 950 ms main-thread startup work and genuine `Animator::BeginFrame` + `Rasterizer::Draw`
       at `1815..1846 ms` skips the early splash/buffer activity and attributes the full `1746.0 ms` window.
    """
    sql_tmpl = MODULE_ROOT / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl"
    rendered_sql, _ = startup_trace_parser.render_perfetto_sql(
        sql_tmpl,
        package=TEST_PKG,
        component=TEST_COMPONENT,
        ui_framework="flutter",
    )

    # Part A: Unconditional stdlib sqlite3 execution of the actual rendered SQL (runs in CI & on X99)
    for case_label, ui_slices, raster_slices, ui_sched in (
        (
            "terra_repro_unrelated_ui_plus_queuebuffer",
            [("UnrelatedInitialization", 290, 295)],
            [("queueBuffer", 300, 305)],
            [],
        ),
        (
            "unrelated_ui_plus_gpu_rasterizer_draw",
            [("UnrelatedInitialization", 290, 295)],
            [("GPURasterizer::Draw", 300, 305)],
            [],
        ),
        (
            "sched_slice_only_ui_plus_gpu_rasterizer_draw",
            [],
            [("GPURasterizer::Draw", 300, 305)],
            [(290, 295)],
        ),
        (
            "vsync_ui_plus_generic_buffer_or_setup",
            [("VsyncProcessCallback", 290, 295)],
            [
                ("GPURasterizer::Setup", 296, 298),
                ("queueBuffer", 298, 301),
                ("BLASTBufferQueue", 301, 303),
                ("eglSwapBuffersWithDamageKHR", 303, 305),
            ],
            [],
        ),
        (
            "out_of_order_raster_before_ui",
            [("VsyncProcessCallback", 300, 305)],
            [("GPURasterizer::Draw", 290, 295)],
            [],
        ),
    ):
        rc_sql, rep_sql = _run_rendered_sql_via_sqlite3(
            rendered_sql,
            ui_slices=ui_slices,
            raster_slices=raster_slices,
            ui_sched_slices=ui_sched,
            startup_end_ms=315,
        )
        assert rc_sql == 2, f"{case_label}: {rep_sql}"
        assert rep_sql["verdict"] == "BLOCKED", f"{case_label}: {rep_sql}"
        assert rep_sql["boundary_status"] == "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY", (
            f"{case_label}: {rep_sql}"
        )

    rc_late_ok, rep_late_ok = _run_rendered_sql_via_sqlite3(
        rendered_sql,
        ui_slices=[("VsyncProcessCallback", 290, 295), ("Animator::BeginFrame", 1815, 1828)],
        raster_slices=[
            ("GPURasterizer::Setup", 296, 299),
            ("queueBuffer", 300, 305),
            ("Rasterizer::Draw", 1829, 1846),
        ],
        startup_end_ms=1850,
    )
    assert rc_late_ok == 0, rep_late_ok
    assert rep_late_ok["verdict"] == "VALID"
    assert rep_late_ok["pre_first_frame_window_ms"] == pytest.approx(1746.0, abs=1.0)
    assert rep_late_ok["frame_attribution_evidence"] == "flutter_ui_and_raster:Rasterizer::Draw"
    assert rep_late_ok["top_nested_slices"][0]["name"] == "OkHttp.executeCall"
    assert rep_late_ok["top_nested_slices"][0]["exclusive_dur_ms"] == pytest.approx(880.0)

    # Part B: Real pinned Perfetto v59.1 trace_processor_shell execution on .pftrace + validate_trace_export_bundle
    tp_bin = _find_pinned_host_trace_processor()
    if tp_bin is not None:
        ms = 1_000_000
        sql_path = tmp_path / "terra_p1.sql"
        sql_path.write_text(rendered_sql, encoding="utf-8")

        base_splash_trace = _build_valid_flutter_cold_trace(
            include_flutter_raster_draw=False,
            include_cold_startup_row=True,
        )
        for case_label, extra_events in (
            (
                "terra_exact_repro",
                [
                    (290 * ms, 6118, "B|6100|UnrelatedInitialization"),
                    (295 * ms, 6118, "E|6100"),
                    (300 * ms, 6119, "B|6100|queueBuffer"),
                    (305 * ms, 6119, "E|6100"),
                ],
            ),
            (
                "unrelated_ui_with_real_raster_draw",
                [
                    (290 * ms, 6118, "B|6100|UnrelatedInitialization"),
                    (295 * ms, 6118, "E|6100"),
                    (300 * ms, 6119, "B|6100|GPURasterizer::Draw"),
                    (305 * ms, 6119, "E|6100"),
                ],
            ),
            (
                "real_ui_with_generic_buffers_and_setup",
                [
                    (290 * ms, 6118, "B|6100|VsyncProcessCallback"),
                    (295 * ms, 6118, "E|6100"),
                    (296 * ms, 6119, "B|6100|GPURasterizer::Setup"),
                    (298 * ms, 6119, "E|6100"),
                    (299 * ms, 6119, "B|6100|queueBuffer"),
                    (302 * ms, 6119, "E|6100"),
                    (302 * ms, 6119, "B|6100|eglSwapBuffers"),
                    (305 * ms, 6119, "E|6100"),
                ],
            ),
            (
                "out_of_order_raster_before_ui",
                [
                    (290 * ms, 6119, "B|6100|GPURasterizer::Draw"),
                    (295 * ms, 6119, "E|6100"),
                    (300 * ms, 6118, "B|6100|VsyncProcessCallback"),
                    (305 * ms, 6118, "E|6100"),
                ],
            ),
        ):
            cand_trace = tmp_path / f"{case_label}.pftrace"
            cand_trace.write_bytes(
                base_splash_trace + _make_ftrace_print_bundle_packet(extra_events)
            )
            proc = subprocess.run(
                [str(tp_bin), "--no-ftrace-raw", "-q", str(sql_path), str(cand_trace)],
                capture_output=True,
                text=True,
                check=True,
            )
            rc_tp, rep_tp = startup_trace_parser.parse_perfetto_csv_output(
                proc.stdout,
                package=TEST_PKG,
                component=TEST_COMPONENT,
                tp_exit_code=proc.returncode,
            )
            assert rc_tp == 2, f"TP {case_label}: {rep_tp}"
            assert rep_tp["verdict"] == "BLOCKED", f"TP {case_label}: {rep_tp}"
            assert rep_tp["boundary_status"] == "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY", (
                f"TP {case_label}: {rep_tp}"
            )

        # End-to-end validate_trace_export_bundle on Terra's exact reproducer trace returns BLOCKED
        ctx_repro = _stage_bundle(tmp_path / "repro_bundle")
        shutil.copy2(tp_bin, ctx_repro["pkg_dir"] / "trace_processor_shell")
        (ctx_repro["pkg_dir"] / "trace_processor_shell").chmod(0o555)
        repro_bytes = base_splash_trace + _make_ftrace_print_bundle_packet(
            [
                (290 * ms, 6118, "B|6100|UnrelatedInitialization"),
                (295 * ms, 6118, "E|6100"),
                (300 * ms, 6119, "B|6100|queueBuffer"),
                (305 * ms, 6119, "E|6100"),
            ]
        )
        ctx_repro["trace_path"].write_bytes(repro_bytes)
        repro_sha = _sha256_bytes(repro_bytes)
        (ctx_repro["trace_path"].parent / "startup.pftrace.sha256").write_text(
            f"{repro_sha}  startup.pftrace\n",
            encoding="utf-8",
        )
        repro_manifest = copy.deepcopy(ctx_repro["manifest"])
        repro_manifest["export"]["trace_sha256"] = repro_sha
        repro_manifest["export"]["size_bytes"] = len(repro_bytes)
        del repro_manifest["report_sha256"]
        repro_manifest["report_sha256"] = _sha256_bytes(
            json.dumps(
                repro_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        ctx_repro["manifest_path"].write_text(
            json.dumps(repro_manifest, indent=2), encoding="utf-8"
        )
        os.utime(
            ctx_repro["manifest_path"], (ctx_repro["now_epoch"] - 5.0, ctx_repro["now_epoch"] - 5.0)
        )

        rc_bundle_blk, rep_bundle_blk = startup_trace_validator.validate_trace_export_bundle(
            package_root=ctx_repro["pkg_dir"],
            mode="fixture-self-test",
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
            expected_config_sha256=ctx_repro["cfg_sha"],
            trace_path=ctx_repro["trace_path"],
            config_pb_path=ctx_repro["cfg_path"],
            export_receipt_path=ctx_repro["manifest_path"],
            lease_json_path=ctx_repro["lease_path"],
            active_runs_json_path=ctx_repro["runs_path"],
            authority_json_path=ctx_repro["auth_path"],
            device_state_json_path=ctx_repro["dev_path"],
            observed_now_epoch=ctx_repro["now_epoch"],
        )
        assert rc_bundle_blk == 2
        assert rep_bundle_blk["verdict"] == "BLOCKED"
        assert (
            "TRACE_CAPABILITY_BLOCKED:BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY"
            in rep_bundle_blk["errors"]
        )
        assert (
            rep_bundle_blk["analysis"]["rejected_analysis"]["boundary_status"]
            == "BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY"
        )

        # Positive control on real trace_processor_shell: early splash + queueBuffer is skipped in favor of late Animator::BeginFrame + Rasterizer::Draw
        late_real_trace = tmp_path / "late_real_flutter.pftrace"
        late_real_bytes = _build_valid_flutter_cold_trace(
            include_flutter_raster_draw=False,
            include_cold_startup_row=False,
        ) + _make_ftrace_print_bundle_packet(
            [
                (100 * ms, 1000, "S|1000|launchingActivity#1|1"),
                (290 * ms, 6118, "B|6100|VsyncProcessCallback"),
                (295 * ms, 6118, "E|6100"),
                (296 * ms, 6119, "B|6100|GPURasterizer::Setup"),
                (299 * ms, 6119, "E|6100"),
                (300 * ms, 6119, "B|6100|queueBuffer"),
                (305 * ms, 6119, "E|6100"),
                (1815 * ms, 6118, "B|6100|Animator::BeginFrame"),
                (1828 * ms, 6118, "E|6100"),
                (1829 * ms, 6119, "B|6100|Rasterizer::Draw"),
                (1846 * ms, 6119, "E|6100"),
                (1850 * ms, 1000, "F|1000|launchingActivity#1|1"),
                (1851 * ms, 1000, f"I|1000|launchingActivity#1:completed-cold:{TEST_PKG}"),
            ]
        )
        late_real_trace.write_bytes(late_real_bytes)
        proc_late = subprocess.run(
            [str(tp_bin), "--no-ftrace-raw", "-q", str(sql_path), str(late_real_trace)],
            capture_output=True,
            text=True,
            check=True,
        )
        rc_tp_ok, rep_tp_ok = startup_trace_parser.parse_perfetto_csv_output(
            proc_late.stdout,
            package=TEST_PKG,
            component=TEST_COMPONENT,
            tp_exit_code=proc_late.returncode,
        )
        assert rc_tp_ok == 0, rep_tp_ok
        assert rep_tp_ok["verdict"] == "VALID"
        assert rep_tp_ok["pre_first_frame_window_ms"] == pytest.approx(1746.0, abs=1.0)
        assert rep_tp_ok["frame_attribution_evidence"] == "flutter_ui_and_raster:Rasterizer::Draw"
        assert rep_tp_ok["top_nested_slices"][0]["name"] == "OkHttp.executeCall"
        assert rep_tp_ok["top_nested_slices"][0]["exclusive_dur_ms"] == pytest.approx(880.0)
