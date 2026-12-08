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

"""Lease-bound CLI commands for APK install, APK identity, device diagnostics, and UID SDK logs (CHE-11783)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from rich.console import Console
import typer

from artemis.interfaces.cli.assertion_exit import (
    EXIT_INCONCLUSIVE,
    native_assertion_exit_code,
)
from artemis.runtime.device_setup_evidence import (
    DEFAULT_DIAGNOSTICS_TIMEOUT_SECONDS,
    DEFAULT_INSTALL_TIMEOUT_SECONDS,
    DEFAULT_LOGCAT_TIMEOUT_SECONDS,
    DEFAULT_MAX_LOG_BYTES,
    DEFAULT_MAX_LOG_LINES,
    SetupEvidenceAuthorizationError,
    SetupEvidenceConfigError,
    collect_device_diagnostics,
    export_uid_scoped_sdk_logs,
    inspect_installed_apk_identity,
    install_apk_leased,
)


def _handle_authorization_failure(console: Console, exc: Exception, assertion_exit: bool) -> None:
    console.print(f"[bold red]Lease/device authorization error:[/bold red] {exc}")
    if assertion_exit:
        console.print(f"ARTEMIS_ASSERTION_EXIT={EXIT_INCONCLUSIVE}")
    raise SystemExit(EXIT_INCONCLUSIVE) from exc


def _finish_command(
    console: Console,
    outcome: dict,
    *,
    report_env_key: str,
    sha_env_key: str,
    assertion_exit: bool,
    extra_lines: list[tuple[str, str]] | None = None,
) -> None:
    console.print(f"{report_env_key}={outcome['report_path']}")
    console.print(f"{sha_env_key}={outcome['report_sha256']}")
    for key, val in extra_lines or ():
        console.print(f"{key}={val}")
    if assertion_exit:
        exit_code = native_assertion_exit_code(outcome)
        console.print(f"ARTEMIS_ASSERTION_EXIT={exit_code}")
        if exit_code:
            raise SystemExit(exit_code)


def apk_install_command(
    device_serial: Annotated[
        str,
        typer.Option("--device-serial", "-s", help="Exact canonical Android device serial."),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option("--locked-app", "-a", help="Locked Android package name."),
    ],
    apk_path: Annotated[
        Path,
        typer.Option("--apk-path", help="Local pinned APK file to install/update with -r."),
    ],
    expected_apk_sha256: Annotated[
        str,
        typer.Option("--expected-apk-sha256", help="Pinned 64-hex SHA-256 digest of --apk-path."),
    ],
    expected_signer_sha256: Annotated[
        str,
        typer.Option(
            "--expected-signer-sha256",
            help="Pinned 64-hex SHA-256 certificate digest verified via host apksigner.",
        ),
    ],
    expected_version_code: Annotated[
        int | None,
        typer.Option("--expected-version-code", help="Optional expected integer versionCode."),
    ] = None,
    expected_version_name: Annotated[
        str | None,
        typer.Option("--expected-version-name", help="Optional expected versionName string."),
    ] = None,
    broker_cleanup: Annotated[
        str,
        typer.Option(
            "--broker-cleanup",
            help="Pre-mutation journal recovery policy: 'preserve-data' (default) or 'uninstall-if-fresh'.",
        ),
    ] = "preserve-data",
    control_socket: Annotated[
        Path | None,
        typer.Option(
            "--control-socket",
            help="DLP-1 leader control socket path (required only for --broker-cleanup uninstall-if-fresh).",
        ),
    ] = None,
    principal: Annotated[
        str | None,
        typer.Option(
            "--principal", help="DLP-1 principal for record-change when uninstall-if-fresh."
        ),
    ] = None,
    lease_id: Annotated[
        str | None,
        typer.Option(
            "--lease-id", help="Optional expected DLP-1 lease_id to verify against handoff."
        ),
    ] = None,
    issue_id: Annotated[
        str | None,
        typer.Option(
            "--issue-id", help="Optional expected Multica issue key/ID to verify against handoff."
        ),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional expected canonical broker device_id."),
    ] = None,
    lease_run_id: Annotated[
        str | None,
        typer.Option("--lease-run-id", help="Optional expected MULTICA_TASK_ID run binding."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Install/pull command timeout in seconds."),
    ] = DEFAULT_INSTALL_TIMEOUT_SECONDS,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir", "-o", help="Output directory for apk_install.json and journal."
        ),
    ] = Path("apk-install-out"),
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into receipts."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into receipts."),
    ] = None,
    case_pin: Annotated[
        str | None,
        typer.Option("--case-pin", help="Immutable testcase revision/digest pin."),
    ] = None,
    app_pin: Annotated[
        str | None,
        typer.Option(
            "--app-pin", help="Optional APK digest pin (must equal --expected-apk-sha256)."
        ),
    ] = None,
    require_lease_handoff: Annotated[
        bool,
        typer.Option(
            "--require-lease-handoff/--no-require-lease-handoff",
            help="Require a valid run-bound ARTEMIS_DEVICE_LEASE_HANDOFF broker lease (always required).",
        ),
    ] = True,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit/--no-assertion-exit",
            help="Map native test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Install or update a pinned APK via data-preserving ``install -r`` under a DLP-1 lease."""
    if not require_lease_handoff:
        raise typer.BadParameter("--no-require-lease-handoff is not permitted for apk-install.")
    console = Console()
    try:
        outcome = install_apk_leased(
            serial=device_serial,
            package=locked_app_package,
            apk_path=apk_path,
            expected_apk_sha256=expected_apk_sha256,
            expected_signer_sha256=expected_signer_sha256,
            expected_version_code=expected_version_code,
            expected_version_name=expected_version_name,
            output_dir=output_dir,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            lease_id=lease_id,
            issue_id=issue_id,
            device_id=device_id,
            lease_run_id=lease_run_id,
            broker_cleanup=broker_cleanup,
            control_socket=control_socket,
            principal=principal,
            timeout_seconds=timeout,
        )
    except SetupEvidenceConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SetupEvidenceAuthorizationError as exc:
        _handle_authorization_failure(console, exc, assertion_exit)
        return

    _finish_command(
        console,
        outcome,
        report_env_key="ARTEMIS_APK_INSTALL_REPORT",
        sha_env_key="ARTEMIS_APK_INSTALL_SHA256",
        assertion_exit=assertion_exit,
        extra_lines=[("ARTEMIS_PRE_MUTATION_JOURNAL", outcome["journal_path"])],
    )


def apk_identity_command(
    device_serial: Annotated[
        str,
        typer.Option("--device-serial", "-s", help="Exact canonical Android device serial."),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option("--locked-app", "-a", help="Locked Android package name."),
    ],
    apk_path: Annotated[
        Path | None,
        typer.Option("--apk-path", help="Pinned local base APK file to compare against."),
    ] = None,
    split_apk_paths: Annotated[
        list[Path] | None,
        typer.Option(
            "--split-apk-path",
            help="Optional pinned split APK path(s) when a multi-APK set is expected.",
        ),
    ] = None,
    expected_apk_sha256: Annotated[
        str | None,
        typer.Option(
            "--expected-apk-sha256", help="Expected 64-hex SHA-256 of the installed base APK."
        ),
    ] = None,
    expected_signer_sha256: Annotated[
        str | None,
        typer.Option(
            "--expected-signer-sha256", help="Expected 64-hex apksigner certificate SHA-256."
        ),
    ] = None,
    lease_id: Annotated[
        str | None,
        typer.Option("--lease-id", help="Optional expected DLP-1 lease_id."),
    ] = None,
    issue_id: Annotated[
        str | None,
        typer.Option("--issue-id", help="Optional expected Multica issue key/ID."),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional expected canonical broker device_id."),
    ] = None,
    lease_run_id: Annotated[
        str | None,
        typer.Option("--lease-run-id", help="Optional expected MULTICA_TASK_ID run binding."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Per-command pull/query timeout in seconds."),
    ] = DEFAULT_INSTALL_TIMEOUT_SECONDS,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir", "-o", help="Output directory for apk_identity.json and receipts."
        ),
    ] = Path("apk-identity-out"),
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into receipts."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into receipts."),
    ] = None,
    case_pin: Annotated[
        str | None,
        typer.Option("--case-pin", help="Immutable testcase revision/digest pin."),
    ] = None,
    app_pin: Annotated[
        str | None,
        typer.Option(
            "--app-pin", help="Recorded pin metadata (never used to infer installed bytes)."
        ),
    ] = None,
    require_lease_handoff: Annotated[
        bool,
        typer.Option(
            "--require-lease-handoff/--no-require-lease-handoff",
            help="Require a valid run-bound ARTEMIS_DEVICE_LEASE_HANDOFF broker lease (always required).",
        ),
    ] = True,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit/--no-assertion-exit",
            help="Map native test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Resolve installed APK path(s), pull and hash bytes, and verify apksigner/package/version."""
    if not require_lease_handoff:
        raise typer.BadParameter("--no-require-lease-handoff is not permitted for apk-identity.")
    console = Console()
    try:
        outcome = inspect_installed_apk_identity(
            serial=device_serial,
            package=locked_app_package,
            apk_path=apk_path,
            split_apk_paths=split_apk_paths or (),
            expected_apk_sha256=expected_apk_sha256,
            expected_signer_sha256=expected_signer_sha256,
            output_dir=output_dir,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            lease_id=lease_id,
            issue_id=issue_id,
            device_id=device_id,
            lease_run_id=lease_run_id,
            require_lease_handoff=True,
            timeout_seconds=timeout,
        )
    except SetupEvidenceConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SetupEvidenceAuthorizationError as exc:
        _handle_authorization_failure(console, exc, assertion_exit)
        return

    _finish_command(
        console,
        outcome,
        report_env_key="ARTEMIS_APK_IDENTITY_REPORT",
        sha_env_key="ARTEMIS_APK_IDENTITY_SHA256",
        assertion_exit=assertion_exit,
    )


def device_diagnostics_command(
    device_serial: Annotated[
        str,
        typer.Option("--device-serial", "-s", help="Exact canonical Android device serial."),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option(
            "--locked-app", "-a", help="Locked Android package name for ART/dexopt inspection."
        ),
    ],
    require_installed_app: Annotated[
        bool,
        typer.Option(
            "--require-installed-app/--allow-uninstalled-app",
            help="Require --locked-app to be installed when evaluating native diagnostic assertions.",
        ),
    ] = True,
    lease_id: Annotated[
        str | None,
        typer.Option("--lease-id", help="Optional expected DLP-1 lease_id."),
    ] = None,
    issue_id: Annotated[
        str | None,
        typer.Option("--issue-id", help="Optional expected Multica issue key/ID."),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional expected canonical broker device_id."),
    ] = None,
    lease_run_id: Annotated[
        str | None,
        typer.Option("--lease-run-id", help="Optional expected MULTICA_TASK_ID run binding."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Per-probe command timeout in seconds."),
    ] = DEFAULT_DIAGNOSTICS_TIMEOUT_SECONDS,
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", "-o", help="Output directory for device_diagnostics.json."),
    ] = Path("device-diagnostics-out"),
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into receipts."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into receipts."),
    ] = None,
    case_pin: Annotated[
        str | None,
        typer.Option("--case-pin", help="Immutable testcase revision/digest pin."),
    ] = None,
    app_pin: Annotated[
        str | None,
        typer.Option("--app-pin", help="Immutable APK/source digest pin."),
    ] = None,
    require_lease_handoff: Annotated[
        bool,
        typer.Option(
            "--require-lease-handoff/--no-require-lease-handoff",
            help="Require a valid run-bound ARTEMIS_DEVICE_LEASE_HANDOFF broker lease (always required).",
        ),
    ] = True,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit/--no-assertion-exit",
            help="Map native test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Collect bounded read-only device class/API/ABI, battery/thermal/display/memory, and ART/dexopt facts."""
    if not require_lease_handoff:
        raise typer.BadParameter(
            "--no-require-lease-handoff is not permitted for device-diagnostics."
        )
    console = Console()
    try:
        outcome = collect_device_diagnostics(
            serial=device_serial,
            package=locked_app_package,
            require_installed_app=require_installed_app,
            output_dir=output_dir,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            lease_id=lease_id,
            issue_id=issue_id,
            device_id=device_id,
            lease_run_id=lease_run_id,
            require_lease_handoff=True,
            timeout_seconds=timeout,
        )
    except SetupEvidenceConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SetupEvidenceAuthorizationError as exc:
        _handle_authorization_failure(console, exc, assertion_exit)
        return

    _finish_command(
        console,
        outcome,
        report_env_key="ARTEMIS_DEVICE_DIAGNOSTICS_REPORT",
        sha_env_key="ARTEMIS_DEVICE_DIAGNOSTICS_SHA256",
        assertion_exit=assertion_exit,
    )


def sdk_logs_command(
    device_serial: Annotated[
        str,
        typer.Option("--device-serial", "-s", help="Exact canonical Android device serial."),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option("--locked-app", "-a", help="Locked Android package name to resolve UID from."),
    ],
    expected_uid: Annotated[
        int | None,
        typer.Option("--expected-uid", help="Optional expected integer app UID (>= 10000)."),
    ] = None,
    since_threadtime: Annotated[
        str | None,
        typer.Option(
            "--since-threadtime",
            help="Optional lower-bound timestamp filter in exact 'MM-DD HH:MM:SS.mmm' format.",
        ),
    ] = None,
    max_lines: Annotated[
        int,
        typer.Option("--max-lines", help="Maximum retained log lines (1..50000)."),
    ] = DEFAULT_MAX_LOG_LINES,
    max_bytes: Annotated[
        int,
        typer.Option("--max-bytes", help="Maximum retained UTF-8 log bytes (1024..10485760)."),
    ] = DEFAULT_MAX_LOG_BYTES,
    require_non_empty: Annotated[
        bool,
        typer.Option(
            "--require-non-empty/--allow-empty",
            help="Require at least one UID-scoped threadtime log entry (default: required).",
        ),
    ] = True,
    required_tags: Annotated[
        list[str] | None,
        typer.Option("--require-tag", help="Optional repeatable logcat tag name assertion."),
    ] = None,
    lease_id: Annotated[
        str | None,
        typer.Option("--lease-id", help="Optional expected DLP-1 lease_id."),
    ] = None,
    issue_id: Annotated[
        str | None,
        typer.Option("--issue-id", help="Optional expected Multica issue key/ID."),
    ] = None,
    device_id: Annotated[
        str | None,
        typer.Option("--device-id", help="Optional expected canonical broker device_id."),
    ] = None,
    lease_run_id: Annotated[
        str | None,
        typer.Option("--lease-run-id", help="Optional expected MULTICA_TASK_ID run binding."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Per-command timeout in seconds."),
    ] = DEFAULT_LOGCAT_TIMEOUT_SECONDS,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir", "-o", help="Output directory for sdk_logs.json and sdk_logs.txt."
        ),
    ] = Path("sdk-logs-out"),
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into receipts."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into receipts."),
    ] = None,
    case_pin: Annotated[
        str | None,
        typer.Option("--case-pin", help="Immutable testcase revision/digest pin."),
    ] = None,
    app_pin: Annotated[
        str | None,
        typer.Option("--app-pin", help="Immutable APK/source digest pin."),
    ] = None,
    require_lease_handoff: Annotated[
        bool,
        typer.Option(
            "--require-lease-handoff/--no-require-lease-handoff",
            help="Require a valid run-bound ARTEMIS_DEVICE_LEASE_HANDOFF broker lease (always required).",
        ),
    ] = True,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit/--no-assertion-exit",
            help="Map native test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Export bounded, app-UID-scoped SDK ``logcat`` lines with verified package-to-UID binding."""
    if not require_lease_handoff:
        raise typer.BadParameter("--no-require-lease-handoff is not permitted for sdk-logs.")
    console = Console()
    try:
        outcome = export_uid_scoped_sdk_logs(
            serial=device_serial,
            package=locked_app_package,
            expected_uid=expected_uid,
            since_threadtime=since_threadtime,
            max_lines=max_lines,
            max_bytes=max_bytes,
            require_non_empty=require_non_empty,
            required_tags=required_tags or (),
            output_dir=output_dir,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            lease_id=lease_id,
            issue_id=issue_id,
            device_id=device_id,
            lease_run_id=lease_run_id,
            require_lease_handoff=True,
            timeout_seconds=timeout,
        )
    except SetupEvidenceConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SetupEvidenceAuthorizationError as exc:
        _handle_authorization_failure(console, exc, assertion_exit)
        return

    _finish_command(
        console,
        outcome,
        report_env_key="ARTEMIS_SDK_LOGS_REPORT",
        sha_env_key="ARTEMIS_SDK_LOGS_SHA256",
        assertion_exit=assertion_exit,
        extra_lines=[
            ("ARTEMIS_SDK_LOGS_FILE", outcome["log_path"]),
            ("ARTEMIS_SDK_LOGS_FILE_SHA256", outcome["log_sha256"]),
        ],
    )
