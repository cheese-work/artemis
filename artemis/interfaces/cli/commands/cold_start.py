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

"""Host-side exact-serial cold-start timing CLI command (``artemis cold-start``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from rich.console import Console
import typer

from artemis.interfaces.cli.assertion_exit import (
    EXIT_INCONCLUSIVE,
    native_assertion_exit_code,
)
from artemis.runtime.cold_start_timing import (
    DEFAULT_RUNS,
    DEFAULT_TIMEOUT_SECONDS,
    ColdStartAuthorizationError,
    ColdStartConfigError,
    measure_cold_start,
)


def cold_start_command(
    device_serial: Annotated[
        str,
        typer.Option(
            "--device-serial",
            "-s",
            help="Exact canonical Android device serial.",
        ),
    ],
    locked_app_package: Annotated[
        str,
        typer.Option(
            "--locked-app",
            "-a",
            help="Locked Android package name.",
        ),
    ],
    component: Annotated[
        str,
        typer.Option(
            "--component",
            "-c",
            help="Explicit launcher component '<package>/<fully.qualified.Activity>'.",
        ),
    ],
    runs: Annotated[
        int,
        typer.Option(
            "--runs",
            help="Number of cold-start attempts to collect (default 10).",
        ),
    ] = DEFAULT_RUNS,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            help="Per-attempt timeout in seconds.",
        ),
    ] = DEFAULT_TIMEOUT_SECONDS,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            "-o",
            help="Directory for cold_start_timing.json and run_outcome.json.",
        ),
    ] = Path("cold-start-out"),
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Run identifier bound into the timing report."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session identifier bound into the timing report."),
    ] = None,
    case_pin: Annotated[
        str | None,
        typer.Option("--case-pin", help="Immutable testcase revision/digest pin."),
    ] = None,
    app_pin: Annotated[
        str | None,
        typer.Option("--app-pin", help="Immutable APK/source digest pin."),
    ] = None,
    state_pin: Annotated[
        str | None,
        typer.Option("--state-pin", help="Predeclared device/app state pin for paired runs."),
    ] = None,
    max_median_ms: Annotated[
        float | None,
        typer.Option(
            "--max-median-ms", help="Optional assertion threshold on median TotalTime (ms)."
        ),
    ] = None,
    max_p90_ms: Annotated[
        float | None,
        typer.Option("--max-p90-ms", help="Optional assertion threshold on p90 TotalTime (ms)."),
    ] = None,
    baseline_report: Annotated[
        Path | None,
        typer.Option(
            "--baseline-report",
            help="Verified baseline cold_start_timing.json used to derive the median ceiling.",
        ),
    ] = None,
    max_median_ratio: Annotated[
        float | None,
        typer.Option(
            "--max-median-ratio",
            help="Multiplier applied to verified baseline median_ms (e.g. 0.8 for >=20% lower).",
        ),
    ] = None,
    baseline_sha256: Annotated[
        str | None,
        typer.Option(
            "--baseline-sha256",
            help="Expected canonical report_sha256 of --baseline-report.",
        ),
    ] = None,
    baseline_app_pin: Annotated[
        str | None,
        typer.Option(
            "--baseline-app-pin",
            help="Expected pins.app_pin of --baseline-report.",
        ),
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
            help="Map native timing test_summary to process exit code (0 pass, 1 fail, 2 inconclusive).",
        ),
    ] = True,
) -> None:
    """Measure exact-serial cold-start ``TotalTime`` rows through Artemis host transport."""
    console = Console()
    try:
        outcome = measure_cold_start(
            serial=device_serial,
            package=locked_app_package,
            component=component,
            runs=runs,
            timeout_seconds=timeout,
            output_dir=output_dir,
            run_id=run_id,
            session_id=session_id,
            case_pin=case_pin,
            app_pin=app_pin,
            state_pin=state_pin,
            max_median_ms=max_median_ms,
            max_p90_ms=max_p90_ms,
            baseline_report=baseline_report,
            max_median_ratio=max_median_ratio,
            baseline_sha256=baseline_sha256,
            baseline_app_pin=baseline_app_pin,
            require_lease_handoff=require_lease_handoff,
        )
    except ColdStartConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except ColdStartAuthorizationError as exc:
        console.print(f"[bold red]Cold-start authorization error:[/bold red] {exc}")
        if assertion_exit:
            console.print(f"ARTEMIS_ASSERTION_EXIT={EXIT_INCONCLUSIVE}")
            raise SystemExit(EXIT_INCONCLUSIVE) from exc
        raise SystemExit(EXIT_INCONCLUSIVE) from exc

    console.print(f"ARTEMIS_TIMING_REPORT={outcome['report_path']}")
    console.print(f"ARTEMIS_TIMING_SHA256={outcome['report_sha256']}")

    if assertion_exit:
        exit_code = native_assertion_exit_code(outcome)
        console.print(f"ARTEMIS_ASSERTION_EXIT={exit_code}")
        if exit_code:
            raise SystemExit(exit_code)
