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

"""App-neutral startup Perfetto configuration, SQL rendering, CSV parsing, and export validation CLI (v2).

Host-only tool: executes zero device shell commands, zero app-data resets, and zero device mutations.
Enforces narrow package-scoped env guard (F6) so unrelated harness variables never trigger false blocks.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

sys.dont_write_bytecode = True

try:
    from artemis.runtime.startup_trace_validation.startup_trace_authority import (
        collect_and_verify_live_authority,
    )
    from artemis.runtime.startup_trace_validation.startup_trace_config import (
        DEFAULT_BUFFER0_KB,
        DEFAULT_BUFFER1_KB,
        DEFAULT_DURATION_MS,
        TraceConfigError,
        write_trace_config_files,
    )
    from artemis.runtime.startup_trace_validation.startup_trace_parser import (
        UI_FRAMEWORKS,
        parse_perfetto_csv_output,
        render_perfetto_sql,
    )
    from artemis.runtime.startup_trace_validation.startup_trace_validator import (
        DEFAULT_MAX_AGE_SECONDS,
        PINNED_PROVENANCE_JSON_SHA256,
        PINNED_SQL_TEMPLATE_SHA256,
        PINNED_TRACE_PROCESSOR_SHA256,
        PINNED_TRACE_PROCESSOR_SIZE_BYTES,
        validate_trace_export_bundle,
        verify_trace_processor_binary,
    )
except ModuleNotFoundError:
    from startup_trace_authority import (
        collect_and_verify_live_authority,
    )
    from startup_trace_config import (
        DEFAULT_BUFFER0_KB,
        DEFAULT_BUFFER1_KB,
        DEFAULT_DURATION_MS,
        TraceConfigError,
        write_trace_config_files,
    )
    from startup_trace_parser import (
        UI_FRAMEWORKS,
        parse_perfetto_csv_output,
        render_perfetto_sql,
    )
    from startup_trace_validator import (
        DEFAULT_MAX_AGE_SECONDS,
        PINNED_PROVENANCE_JSON_SHA256,
        PINNED_SQL_TEMPLATE_SHA256,
        PINNED_TRACE_PROCESSOR_SHA256,
        PINNED_TRACE_PROCESSOR_SIZE_BYTES,
        validate_trace_export_bundle,
        verify_trace_processor_binary,
    )

PACKAGE_ROOT = Path(__file__).resolve().parent

# F6: Restrict environment guard strictly to actual package test/override controls.
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "ARTEMIS_STARTUP_TRACE_SELFTEST_",
    "ARTEMIS_STARTUP_TRACE_OVERRIDE_",
    "CHE11395_SELFTEST_",
    "CHE11395_TRACE_OVERRIDE_",
)
FORBIDDEN_ENV_EXACT: frozenset[str] = frozenset(
    {
        "CHE11395_SELFTEST_MODE",
        "CHE11395_CAPTURE_EPOCH_OVERRIDE",
        "ARTEMIS_STARTUP_TRACE_CLOCK_OVERRIDE",
        "ARTEMIS_STARTUP_TRACE_PIN_OVERRIDE",
        "MULTICA_CLI_BIN",
    }
)


def is_forbidden_env_var(key: str) -> bool:
    return key in FORBIDDEN_ENV_EXACT or any(
        key.startswith(pref) for pref in FORBIDDEN_ENV_PREFIXES
    )


def _enforce_clean_production_env() -> None:
    for key in os.environ:
        if is_forbidden_env_var(key):
            print(
                json.dumps(
                    {
                        "verdict": "BLOCKED",
                        "reason": f"forbidden_package_test_or_override_env:{key}",
                    }
                ),
                file=sys.stderr,
            )
            raise SystemExit(2)


def _cmd_build_config(args: argparse.Namespace) -> int:
    try:
        meta = write_trace_config_files(
            package=args.package,
            out_pb=Path(args.out_pb),
            out_pbtxt=Path(args.out_pbtxt),
            out_meta=Path(args.out_meta) if args.out_meta else None,
            duration_ms=args.duration_ms,
            buffer0_kb=args.buffer0_kb,
            buffer1_kb=args.buffer1_kb,
        )
    except (TraceConfigError, OSError) as exc:
        print(json.dumps({"verdict": "INVALID_CONFIG", "reason": str(exc)}))
        return 2
    print(json.dumps(meta, indent=2, sort_keys=True))
    return 0


def _cmd_render_sql(args: argparse.Namespace) -> int:
    tmpl = (
        Path(args.template)
        if args.template
        else (PACKAGE_ROOT / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl")
    )
    try:
        rendered, meta = render_perfetto_sql(
            tmpl,
            package=args.package,
            component=args.component,
            ui_framework=args.ui_framework,
        )
        out_p = Path(args.out_sql)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered, encoding="utf-8")
    except (TraceConfigError, OSError) as exc:
        print(json.dumps({"verdict": "INVALID_SQL_RENDER", "reason": str(exc)}))
        return 2
    print(json.dumps(meta, indent=2, sort_keys=True))
    return 0


def _cmd_parse_csv(args: argparse.Namespace) -> int:
    csv_path = Path(args.csv)
    if args.tp_exit_code == 0 and (not csv_path.is_file() or csv_path.stat().st_size == 0):
        print(
            json.dumps(
                {
                    "verdict": "INVALID",
                    "boundary_status": "TP_EXECUTION_OR_PARSE_ERROR",
                    "reason": "missing_or_empty_csv",
                }
            )
        )
        return 2
    csv_text = csv_path.read_text(encoding="utf-8") if csv_path.is_file() else ""
    try:
        rc, payload = parse_perfetto_csv_output(
            csv_text,
            package=args.package,
            component=args.component,
            ui_framework=args.ui_framework,
            tp_exit_code=args.tp_exit_code,
        )
    except (TraceConfigError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "verdict": "INVALID",
                    "boundary_status": "PARSER_EXCEPTION",
                    "reason": str(exc),
                }
            )
        )
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return rc


def _cmd_validate_export(args: argparse.Namespace) -> int:
    tp_bin = Path(args.trace_processor_bin) if args.trace_processor_bin else None
    rc, report = validate_trace_export_bundle(
        package_root=PACKAGE_ROOT,
        mode=args.mode,
        issue_id=args.issue_id,
        issue_key=args.issue_key,
        serial=args.serial,
        package=args.package,
        component=args.component,
        executor_agent_id=args.executor_agent_id,
        executor_run_id=args.executor_run_id,
        window_id=args.window_id,
        expected_apk_sha256=args.expected_apk_sha256,
        expected_signer_sha256=args.expected_signer_sha256,
        expected_runner_sha=args.expected_runner_sha,
        expected_config_sha256=args.expected_config_sha256,
        ui_framework=args.ui_framework,
        max_age_seconds=args.max_age_seconds,
        trace_path=Path(args.trace),
        config_pb_path=Path(args.config_pb),
        export_receipt_path=Path(args.export_receipt) if args.export_receipt else None,
        lease_json_path=Path(args.lease_json) if args.lease_json else None,
        inventory_json_path=Path(args.inventory_json) if args.inventory_json else None,
        active_runs_json_path=Path(args.active_runs_json) if args.active_runs_json else None,
        authority_json_path=Path(args.authority_json) if args.authority_json else None,
        admission_root_id=args.admission_root_id,
        expected_admission_body_sha256=args.expected_admission_body_sha256,
        lease_id=args.lease_id,
        operator_window_json_path=(
            Path(args.operator_window_json) if args.operator_window_json else None
        ),
        admission_receipt_out_path=(Path(args.admission_json) if args.admission_json else None),
        apk_identity_json_path=Path(args.apk_identity_json) if args.apk_identity_json else None,
        pre_diagnostics_json_path=(
            Path(args.pre_diagnostics_json) if args.pre_diagnostics_json else None
        ),
        post_diagnostics_json_path=(
            Path(args.post_diagnostics_json) if args.post_diagnostics_json else None
        ),
        device_state_json_path=Path(args.device_state_json) if args.device_state_json else None,
        trace_processor_bin=tp_bin,
        out_report_path=Path(args.out_report) if args.out_report else None,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return rc


def _cmd_verify_trace_processor(args: argparse.Namespace) -> int:
    tp_bin = Path(args.bin) if args.bin else (PACKAGE_ROOT / "trace_processor_shell")
    prov = PACKAGE_ROOT / "TRACE_PROCESSOR_PROVENANCE.json"
    errors, sha = verify_trace_processor_binary(tp_bin, provenance_path=prov)
    if errors:
        print(json.dumps({"verdict": "INVALID_PINS", "errors": errors}, indent=2, sort_keys=True))
        return 2
    print(
        json.dumps(
            {
                "verdict": "OK",
                "binary": str(tp_bin),
                "sha256": sha,
                "size_bytes": PINNED_TRACE_PROCESSOR_SIZE_BYTES,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _cmd_fetch_trace_processor(args: argparse.Namespace) -> int:
    prov_path = PACKAGE_ROOT / "TRACE_PROCESSOR_PROVENANCE.json"
    if prov_path.is_symlink() or not prov_path.is_file():
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "missing_provenance_json"}))
        return 2
    if hashlib.sha256(prov_path.read_bytes()).hexdigest() != PINNED_PROVENANCE_JSON_SHA256:
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "tampered_provenance_json"}))
        return 2
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    url = prov["distribution_contract"]["upstream_urls"][0]
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with urllib.request.urlopen(url, timeout=60.0) as resp:
            data = resp.read(PINNED_TRACE_PROCESSOR_SIZE_BYTES + 1)
        actual_sha = hashlib.sha256(data).hexdigest()
        if (
            len(data) != PINNED_TRACE_PROCESSOR_SIZE_BYTES
            or actual_sha != PINNED_TRACE_PROCESSOR_SHA256
        ):
            print(
                json.dumps(
                    {
                        "verdict": "INVALID_PINS",
                        "reason": "downloaded_trace_processor_digest_or_size_mismatch",
                        "size_bytes": len(data),
                        "sha256": actual_sha,
                    }
                )
            )
            return 2
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o555)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, out_path)
    except (OSError, urllib.error.URLError) as exc:
        print(json.dumps({"verdict": "FETCH_FAILED", "reason": str(exc)}))
        return 2
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    print(
        json.dumps(
            {
                "verdict": "OK",
                "out": str(out_path),
                "sha256": PINNED_TRACE_PROCESSOR_SHA256,
                "size_bytes": PINNED_TRACE_PROCESSOR_SIZE_BYTES,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _cmd_collect_host_snapshots(args: argparse.Namespace) -> int:
    """Collect live DLP-1 lease status and Multica active-runs JSON snapshots without hand-made JSON."""
    device_lease_bin = Path("/home/congvc/.local/bin/device-lease")
    multica_cli = os.environ.get("MULTICA_CLI_PATH", "").strip()
    if not device_lease_bin.is_file():
        print(json.dumps({"verdict": "BLOCKED", "reason": "missing_device_lease_cli"}))
        return 2
    if not multica_cli or not Path(multica_cli).is_file():
        print(json.dumps({"verdict": "BLOCKED", "reason": "missing_MULTICA_CLI_PATH"}))
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    lease_proc = subprocess.run(
        [
            str(device_lease_bin),
            "status",
            "--lease-id",
            args.lease_id,
            "--principal",
            args.executor_agent_id,
            "--run-id",
            args.executor_run_id,
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if lease_proc.returncode != 0:
        print(
            json.dumps(
                {
                    "verdict": "BLOCKED",
                    "reason": f"device_lease_status_failed:{lease_proc.returncode}",
                }
            )
        )
        return 2
    try:
        lease_data = json.loads(lease_proc.stdout)
    except json.JSONDecodeError as exc:
        print(json.dumps({"verdict": "BLOCKED", "reason": f"malformed_lease_json:{exc}"}))
        return 2

    runs_proc = subprocess.run(
        [multica_cli, "issue", "runs", args.issue_id, "--active", "--output", "json"],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if runs_proc.returncode != 0:
        print(
            json.dumps(
                {
                    "verdict": "BLOCKED",
                    "reason": f"multica_issue_runs_failed:{runs_proc.returncode}",
                }
            )
        )
        return 2
    try:
        runs_data = json.loads(runs_proc.stdout)
    except json.JSONDecodeError as exc:
        print(json.dumps({"verdict": "BLOCKED", "reason": f"malformed_runs_json:{exc}"}))
        return 2

    now_iso = datetime.now(UTC).isoformat()
    lease_out = out_dir / "live_lease_status.json"
    runs_out = out_dir / "live_active_runs.json"

    lease_env = {
        "producer": "dlp1.device_lease_status.v1",
        "observed_at_utc": now_iso,
        "status": lease_data,
    }
    runs_env = {
        "producer": "multica_cli.issue_runs_active.v1",
        "observed_at_utc": now_iso,
        "runs": runs_data,
    }
    for path, payload in ((lease_out, lease_env), (runs_out, runs_env)):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")

    print(
        json.dumps(
            {
                "verdict": "OK",
                "observed_at_utc": now_iso,
                "lease_json": str(lease_out),
                "active_runs_json": str(runs_out),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _cmd_collect_live_authority(args: argparse.Namespace) -> int:
    """Fetch live che11395.device_admission.v1 root, active runs, and lease status within <= 5s."""
    rc, receipt = collect_and_verify_live_authority(
        issue_id=args.issue_id,
        issue_key=args.issue_key,
        admission_root_id=args.admission_root_id,
        expected_admission_body_sha256=args.expected_admission_body_sha256,
        serial=args.serial,
        executor_agent_id=args.executor_agent_id,
        executor_run_id=args.executor_run_id,
        window_id=args.window_id,
        lease_id=args.lease_id,
        required_operation=args.required_operation,
        expected_runner_sha=args.expected_runner_sha,
        expected_apk_sha256=args.expected_apk_sha256,
        expected_signer_sha256=args.expected_signer_sha256,
        expected_config_sha256=args.expected_config_sha256,
        mode=args.mode,
        operator_window_json_path=(
            Path(args.operator_window_json) if args.operator_window_json else None
        ),
        out_receipt_path=Path(args.admission_json) if args.admission_json else None,
    )
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return rc


def _cmd_self_check_pins(args: argparse.Namespace) -> int:
    sql_tmpl = PACKAGE_ROOT / "sql" / "top5_pre_first_frame_slices_v2.sql.tmpl"
    prov_path = PACKAGE_ROOT / "TRACE_PROCESSOR_PROVENANCE.json"
    if not sql_tmpl.is_file() or sql_tmpl.is_symlink():
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "missing_or_symlink_sql_template"}))
        return 2
    if hashlib.sha256(sql_tmpl.read_bytes()).hexdigest() != PINNED_SQL_TEMPLATE_SHA256:
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "sql_template_sha256_mismatch"}))
        return 2
    if not prov_path.is_file() or prov_path.is_symlink():
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "missing_or_symlink_provenance"}))
        return 2
    if hashlib.sha256(prov_path.read_bytes()).hexdigest() != PINNED_PROVENANCE_JSON_SHA256:
        print(json.dumps({"verdict": "INVALID_PINS", "reason": "provenance_sha256_mismatch"}))
        return 2

    tp_bin = (
        Path(args.trace_processor_bin)
        if args.trace_processor_bin
        else (PACKAGE_ROOT / "trace_processor_shell")
    )
    if tp_bin.exists() or args.require_trace_processor:
        tp_errs, _ = verify_trace_processor_binary(tp_bin, provenance_path=prov_path)
        if tp_errs:
            print(json.dumps({"verdict": "INVALID_PINS", "errors": tp_errs}))
            return 2

    sha_file = PACKAGE_ROOT / "SHA256SUMS"
    entries: dict[str, str] = {}
    if sha_file.is_file():
        for line in sha_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            expected_sha, rel = line.strip().split(None, 1)
            rel_clean = rel.lstrip("*").strip()
            target = PACKAGE_ROOT / rel_clean
            if not target.is_file() or target.is_symlink():
                print(json.dumps({"verdict": "INVALID_PINS", "reason": f"missing:{rel_clean}"}))
                return 2
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                print(
                    json.dumps(
                        {"verdict": "INVALID_PINS", "reason": f"sha256_mismatch:{rel_clean}"}
                    )
                )
                return 2
            entries[rel_clean] = actual_sha
    print(
        json.dumps(
            {
                "verdict": "OK",
                "pinned_sql_template_sha256": PINNED_SQL_TEMPLATE_SHA256,
                "pinned_provenance_sha256": PINNED_PROVENANCE_JSON_SHA256,
                "pinned_trace_processor_sha256": PINNED_TRACE_PROCESSOR_SHA256,
                "verified_manifest_entries": len(entries),
                "hashes": entries,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="App-neutral Perfetto startup trace configuration & fail-closed validator (v2)"
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_cfg = sub.add_parser(
        "build-config",
        help="Generate deterministic privacy-safe DISCARD Perfetto TraceConfig (.pb + .pbtxt)",
    )
    p_cfg.add_argument("--package", required=True)
    p_cfg.add_argument("--duration-ms", type=int, default=DEFAULT_DURATION_MS)
    p_cfg.add_argument("--buffer0-kb", type=int, default=DEFAULT_BUFFER0_KB)
    p_cfg.add_argument("--buffer1-kb", type=int, default=DEFAULT_BUFFER1_KB)
    p_cfg.add_argument("--out-pb", required=True)
    p_cfg.add_argument("--out-pbtxt", required=True)
    p_cfg.add_argument("--out-meta")
    p_cfg.set_defaults(func=_cmd_build_config)

    p_sql = sub.add_parser(
        "render-sql", help="Render app-neutral PerfettoSQL v2 for an exact package/component"
    )
    p_sql.add_argument("--package", required=True)
    p_sql.add_argument("--component", required=True)
    p_sql.add_argument("--ui-framework", choices=UI_FRAMEWORKS, default="flutter")
    p_sql.add_argument("--template")
    p_sql.add_argument("--out-sql", required=True)
    p_sql.set_defaults(func=_cmd_render_sql)

    p_csv = sub.add_parser(
        "parse-csv", help="Fail-closed parse trace_processor_shell v2 CSV output"
    )
    p_csv.add_argument("--csv", required=True)
    p_csv.add_argument("--package", required=True)
    p_csv.add_argument("--component", required=True)
    p_csv.add_argument("--ui-framework", choices=UI_FRAMEWORKS, default="flutter")
    p_csv.add_argument("--tp-exit-code", type=int, default=0)
    p_csv.set_defaults(func=_cmd_parse_csv)

    p_val = sub.add_parser(
        "validate-export",
        help="Fail-closed validate pins, producers, freshness, authority, device evidence, and trace",
    )
    p_val.add_argument("--mode", choices=("production", "fixture-self-test"), default="production")
    p_val.add_argument("--ui-framework", choices=UI_FRAMEWORKS, default="flutter")
    p_val.add_argument("--max-age-seconds", type=float, default=DEFAULT_MAX_AGE_SECONDS)
    p_val.add_argument("--issue-id", required=True)
    p_val.add_argument("--issue-key", required=True)
    p_val.add_argument("--serial", required=True)
    p_val.add_argument("--package", required=True)
    p_val.add_argument("--component", required=True)
    p_val.add_argument("--executor-agent-id", required=True)
    p_val.add_argument("--executor-run-id", required=True)
    p_val.add_argument("--window-id", required=True)
    p_val.add_argument("--expected-apk-sha256", required=True)
    p_val.add_argument("--expected-signer-sha256", required=True)
    p_val.add_argument("--expected-runner-sha", required=True)
    p_val.add_argument("--expected-config-sha256")
    p_val.add_argument("--trace", required=True)
    p_val.add_argument("--config-pb", required=True)
    p_val.add_argument(
        "--export-receipt",
        help="Path to CHE-11780 artemis.perfetto_startup_trace.v1 manifest (missing -> BLOCKED)",
    )
    p_val.add_argument(
        "--lease-json",
        help="Path to DLP-1 device-lease status JSON (missing -> BLOCKED)",
    )
    p_val.add_argument(
        "--inventory-json",
        help="Optional path to DLP-1 device-lease inventory JSON",
    )
    p_val.add_argument(
        "--active-runs-json",
        help="Path to multica issue runs --active --output json (missing -> BLOCKED)",
    )
    p_val.add_argument(
        "--authority-json",
        help="Offline synthetic authority fixture (fixture-self-test only; rejected in production)",
    )
    p_val.add_argument(
        "--admission-root-id",
        help="Pinned Sol che11395.device_admission.v1 comment root UUID (fetched live via $MULTICA_CLI_PATH)",
    )
    p_val.add_argument(
        "--expected-admission-body-sha256",
        help="Pinned 64-hex SHA-256 of Sol's che11395.device_admission.v1 comment body",
    )
    p_val.add_argument(
        "--lease-id",
        help="Exact DLP-1 broker lease_id bound to the admission window and executor run",
    )
    p_val.add_argument(
        "--operator-window-json",
        help="Offline synthetic operator-window fixture (fixture-self-test only; rejected in production)",
    )
    p_val.add_argument(
        "--admission-json",
        help="Traceable output path for the stage-bound live authority re-fetch receipt",
    )
    p_val.add_argument(
        "--apk-identity-json",
        help="Path to CHE-11783 apk_identity.json (artemis.apk_identity.v1)",
    )
    p_val.add_argument(
        "--pre-diagnostics-json",
        help="Path to pre-capture CHE-11783 device_diagnostics.json (artemis.device_diagnostics.v1)",
    )
    p_val.add_argument(
        "--post-diagnostics-json",
        help="Path to post-capture CHE-11783 device_diagnostics.json (artemis.device_diagnostics.v1)",
    )
    p_val.add_argument(
        "--device-state-json",
        help="Optional bundle JSON grouping apk_identity, pre_diagnostics, and post_diagnostics",
    )
    p_val.add_argument("--trace-processor-bin")
    p_val.add_argument("--out-report")
    p_val.set_defaults(func=_cmd_validate_export)

    p_vtp = sub.add_parser(
        "verify-trace-processor",
        help="Verify trace_processor_shell binary against TRACE_PROCESSOR_PROVENANCE.json",
    )
    p_vtp.add_argument("--bin")
    p_vtp.set_defaults(func=_cmd_verify_trace_processor)

    p_ftp = sub.add_parser(
        "fetch-trace-processor",
        help="Download and SHA-256 verify pinned Perfetto v59.1 trace_processor_shell",
    )
    p_ftp.add_argument("--out", required=True)
    p_ftp.set_defaults(func=_cmd_fetch_trace_processor)

    p_snap = sub.add_parser(
        "collect-host-snapshots",
        help="Collect live DLP-1 device-lease status and Multica active-runs snapshots",
    )
    p_snap.add_argument("--issue-id", required=True)
    p_snap.add_argument("--lease-id", required=True)
    p_snap.add_argument("--executor-agent-id", required=True)
    p_snap.add_argument("--executor-run-id", required=True)
    p_snap.add_argument("--out-dir", required=True)
    p_snap.set_defaults(func=_cmd_collect_host_snapshots)

    p_auth = sub.add_parser(
        "collect-live-authority",
        help="Fetch live Sol che11395.device_admission.v1 root, active runs, and lease status (<=5s)",
    )
    p_auth.add_argument("--mode", choices=("production", "fixture-self-test"), default="production")
    p_auth.add_argument("--issue-id", required=True)
    p_auth.add_argument("--issue-key", required=True)
    p_auth.add_argument("--admission-root-id", required=True)
    p_auth.add_argument("--expected-admission-body-sha256", required=True)
    p_auth.add_argument("--serial", required=True)
    p_auth.add_argument("--executor-agent-id", required=True)
    p_auth.add_argument("--executor-run-id", required=True)
    p_auth.add_argument("--window-id", required=True)
    p_auth.add_argument("--lease-id", required=True)
    p_auth.add_argument("--required-operation", default="perfetto_startup_trace")
    p_auth.add_argument("--expected-runner-sha", required=True)
    p_auth.add_argument("--expected-apk-sha256", required=True)
    p_auth.add_argument("--expected-signer-sha256", required=True)
    p_auth.add_argument("--expected-config-sha256")
    p_auth.add_argument(
        "--operator-window-json",
        help="Offline synthetic operator-window fixture (fixture-self-test only; rejected in production)",
    )
    p_auth.add_argument("--admission-json")
    p_auth.set_defaults(func=_cmd_collect_live_authority)

    p_pins = sub.add_parser(
        "self-check-pins",
        help="Verify immutable package SHA256SUMS, SQL template pin, and trace_processor_shell",
    )
    p_pins.add_argument("--trace-processor-bin")
    p_pins.add_argument("--require-trace-processor", action="store_true")
    p_pins.set_defaults(func=_cmd_self_check_pins)

    return parser


def main() -> int:
    _enforce_clean_production_env()
    parser = build_arg_parser()
    try:
        args = parser.parse_args()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
