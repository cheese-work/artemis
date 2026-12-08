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

"""Host-side lease-bound Perfetto startup trace CLI command (``artemis perfetto-startup``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from rich.console import Console
import typer

from artemis.interfaces.cli.assertion_exit import (
    EXIT_INCONCLUSIVE,
    native_assertion_exit_code,
)
from artemis.runtime.perfetto_startup_trace import (
    DEFAULT_LAUNCH_TIMEOUT_SECONDS,
    DEFAULT_READY_TIMEOUT_SECONDS,
    DEFAULT_STOP_TIMEOUT_SECONDS,
    DEFAULT_WARMUP_SECONDS,
    PerfettoStartupAuthorizationError,
    PerfettoStartupConfigError,
    PerfettoStartupExecutionError,
    capture_startup_trace,
)


def perfetto_startup_command(
    device_serial: Annotated[
        str,
        typer.Option("--device-serial", "-s", help="Exact canonical Android device serial."),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option("--locked-app", "-a", help="Locked Android package name."),
    ],
    component: Annotated[
        str,
        typer.Option(
            "--component",
            "-c",
            help="Explicit launcher component '<package>/<fully.qualified.Activity>'.",
        ),
    ],
    config: Annotated[
        Path,
        typer.Option("--config", help="Host path to immutable Perfetto .pb or .pbtxt config."),
    ],
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            "-o",
            help="Directory for startup.pftrace, startup.pftrace.sha256, perfetto_startup_trace.json, and run_outcome.json.",
        ),
    ] = Path("perfetto-startup-out"),
    config_format: Annotated[
        str,
        typer.Option("--config-format", help="Perfetto config format: auto, pb, or pbtxt."),
    ] = "auto",
    ready_timeout: Annotated[
        float,
        typer.Option("--ready-timeout", help="Seconds to wait for Perfetto session readiness."),
    ] = DEFAULT_READY_TIMEOUT_SECONDS,
    warmup: Annotated[
        float,
        typer.Option("--warmup", help="Seconds to settle after readiness before launch."),
    ] = DEFAULT_WARMUP_SECONDS,
    launch_timeout: Annotated[
        float,
        typer.Option("--launch-timeout", help="Seconds to wait for synchronized am start -W -S."),
    ] = DEFAULT_LAUNCH_TIMEOUT_SECONDS,
    stop_timeout: Annotated[
        float,
        typer.Option("--stop-timeout", help="Seconds to wait for Perfetto flush and exit."),
    ] = DEFAULT_STOP_TIMEOUT_SECONDS,
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into the trace manifest."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into the trace manifest."),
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
            "--require-lease-handoff",
            help="Fail closed unless ARTEMIS_DEVICE_LEASE_HANDOFF is present and admitted.",
        ),
    ] = False,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit/--no-assertion-exit",
            help="Map native trace test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Capture a lease-bound, synchronized Android cold-start Perfetto trace."""
    console = Console()
    try:
        outcome = capture_startup_trace(
            serial=device_serial,
            package=locked_app_package,
            component=component,
            config_path=config,
            output_dir=output_dir,
            config_format=config_format,
            ready_timeout_seconds=ready_timeout,
            warmup_seconds=warmup,
            launch_timeout_seconds=launch_timeout,
            stop_timeout_seconds=stop_timeout,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            require_lease_handoff=require_lease_handoff,
        )
    except PerfettoStartupConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except (PerfettoStartupAuthorizationError, PerfettoStartupExecutionError) as exc:
        console.print(f"[bold red]Perfetto startup trace error:[/bold red] {exc}")
        if assertion_exit:
            typer.echo(f"ARTEMIS_ASSERTION_EXIT={EXIT_INCONCLUSIVE}")
        raise SystemExit(EXIT_INCONCLUSIVE) from exc

    typer.echo(f"ARTEMIS_PERFETTO_MANIFEST={outcome['manifest_path']}")
    typer.echo(f"ARTEMIS_PERFETTO_MANIFEST_SHA256={outcome['manifest_sha256']}")
    typer.echo(f"ARTEMIS_PERFETTO_TRACE={outcome['trace_path']}")
    typer.echo(f"ARTEMIS_PERFETTO_TRACE_SHA256={outcome['trace_sha256']}")

    if assertion_exit:
        exit_code = native_assertion_exit_code(outcome)
        typer.echo(f"ARTEMIS_ASSERTION_EXIT={exit_code}")
        if exit_code:
            raise SystemExit(exit_code)
