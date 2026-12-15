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

"""Task execution command (artemis run)."""

from artemis import Agent, Builders
from artemis.sdk.types.task import AgentProfile
from artemis.utils.cli_helpers import display_device_status
import asyncio
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Annotated

from langchain_core.callbacks.base import Callbacks
from artemis.config import checker_overrides_for_level, initialize_llm_config, settings
from artemis.runtime.endpoint_transport import EndpointTransport
from artemis.config.attempt_lifecycle_hooks import (
    record_attempt_manifest,
    reconcile_and_store_verdict,
)
from artemis.interfaces.cli.assertion_exit import (
    EXIT_INCONCLUSIVE,
    merge_timing_test_summary,
    native_assertion_exit_code,
    require_native_scope,
)
from artemis.runtime.device_setup_evidence import (
    SetupEvidenceAuthorizationError,
    SetupEvidenceConfigError,
    validate_run_lease_handoff,
)
from artemis.runtime.lifecycle import finish_trace
from artemis.utils.startup_progress import publish_startup_progress
from third_party.mobile_use.main import (
    GoalArgument,
    OutputDescriptionOption,
    TestNameOption,
    TracesPathOption,
    VideoRecordingToolsOption,
    ensure_video_recording_available,
    new_default_config_builder,
    run_automation,
)
from third_party.mobile_use.utils.cli_helpers import display_local_device_status
from third_party.mobile_use.utils.logger import get_logger
import signal
from rich.console import Console
from rich.panel import Panel
import typer

logger = get_logger(__name__)


async def execute_task(
    goal: str,
    device_serial: str | None = None,
    session_id: str | None = None,
    locked_app_package: str | None = None,
    test_name: str | None = None,
    traces_output_path_str: str | None = None,
    output_description: str | None = None,
    graph_config_callbacks: Callbacks = [],
    video_recording_tools_enabled: bool | None = None,
    profile: str | None = None,
    app_path: str | None = None,
    enable_planner_validation: bool | None = None,
    enable_committee: bool | None = None,
    enable_checker: bool | None = None,
    enable_step_summarizer: bool | None = None,
    enable_outputter: bool | None = None,
    force_output_synthesis: bool | None = None,
    explorer_version: str | None = None,
    explorer_flash_mode: str | None = None,
    explorer_pro_mode: str | None = None,
    verification_level: str | None = None,
    run_id: str | None = None,
    assertion_exit: bool = False,
    timing_report: str | None = None,
    timing_component: str | None = None,
    timing_endpoint: str | None = None,
    timing_runner_sha: str | None = None,
    timing_case_pin: str | None = None,
    timing_app_pin: str | None = None,
    timing_state_pin: str | None = None,
    timing_sha256: str | None = None,
    timing_runs: int | None = None,
    timing_max_median_ms: float | None = None,
    timing_max_p90_ms: float | None = None,
    timing_baseline_report: str | None = None,
    timing_baseline_sha256: str | None = None,
    timing_baseline_app_pin: str | None = None,
    timing_max_median_ratio: float | None = None,
    require_lease_handoff: bool = False,
    _chat_turn: bool = False,
) -> None:
    """Executes a single mobile automation task end-to-end.

    Args:
        goal: Target objective to achieve on the mobile device.
        locked_app_package: Optional package name to constrain actions to.
        test_name: Optional test identifier for trace directory naming.
        traces_output_path_str: Destination path for recording traces.
        output_description: Structured natural language output description.
        graph_config_callbacks: LangGraph callback handlers.
        video_recording_tools_enabled: Whether screen video analyzer is enabled.
        profile: Execution profile ('flash' for fast reactive loop, 'pro' for full graph).
        app_path: Optional local APK path to install prior to execution.
        enable_planner_validation: Explicit override to enable/disable async planner validation.
        enable_committee: Explicit override to enable/disable Multi-Agent Committee tool.
        explorer_version: Override the fallback Explorer tier ('flash', 'pro', or 'ultra').
        explorer_flash_mode: Override the Explorer tier for the Flash execution profile.
        explorer_pro_mode: Override the Explorer tier for the Pro execution profile.
        verification_level: Coarse Checker preset ('off', 'final', 'checkpoints',
            'strict'); applied before the explicit ``enable_checker`` switch.
        run_id: Gate 1 batch-grouping key for this attempt's manifest (see
            ``artemis.config.attempt_lifecycle_hooks``); defaults to the
            effective session id when omitted.
        assertion_exit: Opt-in. Map the native test summary to a process exit
            (``SystemExit``: 1 assertion FAIL, 2 missing/incomplete evidence)
            and let an ``Agent.clean()`` failure propagate. Requires
            ``profile='pro'`` and explicit ``device_serial`` and
            ``locked_app_package``; chat sessions are unsupported.
    """
    chat_identity = os.getenv("ARTEMIS_CHAT_SESSION_ID")
    if require_lease_handoff:
        if not device_serial or not str(device_serial).strip():
            raise SetupEvidenceConfigError(
                "require_lease_handoff mandates an explicit device_serial."
            )
        validate_run_lease_handoff(
            serial=device_serial,
            require_lease_handoff=True,
            check_broker_status=True,
        )
    timing_expectations = (
        timing_component,
        timing_endpoint,
        timing_runner_sha,
        timing_case_pin,
        timing_app_pin,
        timing_state_pin,
        timing_sha256,
        timing_runs,
        timing_max_median_ms,
        timing_max_p90_ms,
        timing_baseline_report,
        timing_baseline_sha256,
        timing_baseline_app_pin,
        timing_max_median_ratio,
    )
    if any(value is not None for value in timing_expectations) and not timing_report:
        raise ValueError("timing expectation flags require --timing-report")
    if timing_report and not assertion_exit:
        raise ValueError("timing-report requires --assertion-exit")
    if timing_report and not (isinstance(run_id, str) and run_id.strip()):
        raise ValueError("timing-report requires an explicit run_id")
    if assertion_exit:
        require_native_scope(profile, device_serial, locked_app_package)
    if chat_identity and not _chat_turn:
        from artemis.config import DB_PATH
        from artemis.data_engine.chat_sessions import ChatStore
        from artemis.runtime import DeviceExecutionLock
        from artemis.runtime.chat_session_worker import follow_up_goal, run_chat_session

        options = locals().copy()
        options = {
            key: value
            for key, value in options.items()
            if key in execute_task.__annotations__ and key != "return"
        }
        serial = device_serial or os.getenv("ADB_DEVICE_SERIAL")
        if not serial:
            raise RuntimeError("session_device_unavailable: the session has no pinned phone")
        store = ChatStore(DB_PATH)
        root = store.get(chat_identity)["session_id"]
        lease = DeviceExecutionLock(serial, session_id=root, ingress="frontend")
        config_snapshot = store.launch_config(root) or {}

        async def execute_turn(turn):
            from apps.admin_console.database.repositories.session_repository import session_repo

            if session_repo.get_session_by_id(turn["turn_id"]) is None:
                if not session_repo.create_queued_session(
                    turn["turn_id"],
                    turn["goal"],
                    profile or "flash",
                    serial,
                    requested_by=config_snapshot.get("requested_by"),
                    device_binding=config_snapshot.get("device_binding"),
                    model=config_snapshot.get("model"),
                ):
                    raise RuntimeError("Could not create follow-up evidence record")
            DeviceExecutionLock.annotate_active_owner(session_id=root)
            os.environ["ARTEMIS_CHAT_FOLLOW_UP"] = "1" if turn["number"] > 1 else "0"
            os.environ["ARTEMIS_CHAT_TURN_STARTED"] = "1"
            try:
                result = (
                    await asyncio.gather(
                        execute_task(
                            **{
                                **options,
                                "goal": follow_up_goal(turn),
                                "session_id": turn["turn_id"],
                                "_chat_turn": True,
                                "run_id": run_id if turn["number"] == 1 else turn["turn_id"],
                                "app_path": app_path if turn["number"] == 1 else None,
                                "test_name": test_name
                                if turn["number"] == 1
                                else f"{test_name or 'chat'}_turn_{turn['number']}",
                            }
                        ),
                        return_exceptions=True,
                    )
                )[0]
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, Exception):
                    session_repo.lifecycle.finish(turn["turn_id"], "failed", error=str(result))
                    raise result
                session_repo.lifecycle.settle_worker_exit(turn["turn_id"], 0, False)
            except asyncio.CancelledError:
                session_repo.lifecycle.finish(turn["turn_id"], "cancelled")
                raise
            finally:
                DeviceExecutionLock.annotate_active_owner(session_id=root)

        await run_chat_session(
            store,
            root,
            lease,
            execute_turn,
            idle_seconds=float(os.getenv("ARTEMIS_CHAT_IDLE_SECONDS", "300")),
        )
        return

    effective_sid = (
        session_id
        or os.getenv("ARTEMIS_SESSION_ID")
        or os.getenv("ARTEMIS_CLOUD_SESSION_ID")
        or str(uuid.uuid4())
    )
    # ARTEMIS_SESSION_ID is a process-global env var, but effective_sid is a
    # per-invocation identity -- an explicit session_id arg (or a generated
    # fallback) must never bleed into a later execute_task() call in the same
    # process. Snapshot whatever was there before this call and restore it
    # (or delete the key if it wasn't set) in the finally below, which covers
    # both the initialize_llm_config() failure path and the main run.
    _prior_session_id_env = os.environ.get("ARTEMIS_SESSION_ID")
    os.environ["ARTEMIS_SESSION_ID"] = str(effective_sid)
    if not os.environ.get("ARTEMIS_TASK_INGRESS"):
        os.environ["ARTEMIS_TASK_INGRESS"] = "cli"
    try:
        publish_startup_progress(
            "configuration",
            "Loading the run configuration",
            session_id=str(effective_sid) if effective_sid else None,
        )

        try:
            llm_config = initialize_llm_config()
        except Exception as exc:
            if effective_sid:
                try:
                    finish_trace(str(effective_sid), "failed", error=str(exc))
                except (OSError, ValueError, sqlite3.Error):
                    logger.exception(
                        "Could not record configuration failure for session %s", effective_sid
                    )
            raise
        agent_profile = AgentProfile(name="default", llm_config=llm_config)
        config = Builders.AgentConfig.with_default_profile(profile=agent_profile)

        if video_recording_tools_enabled is not None:
            config.with_video_recording_tools(enabled=video_recording_tools_enabled)

        if enable_planner_validation is not None:
            config.with_planner_validation(enabled=enable_planner_validation)

        if enable_committee is not None:
            config.with_committee(enabled=enable_committee)

        if verification_level is not None:
            config.with_checker(**checker_overrides_for_level(verification_level))

        if enable_checker is not None:
            config.with_checker(enabled=enable_checker)

        if enable_step_summarizer is not None:
            config.with_flash_step_summarizer(enabled=enable_step_summarizer)

        if enable_outputter is not None or force_output_synthesis is not None:
            config.with_outputter(
                enabled=enable_outputter if enable_outputter is not None else True,
                force_synthesis=bool(force_output_synthesis),
            )

        if (
            explorer_version is not None
            or explorer_flash_mode is not None
            or explorer_pro_mode is not None
        ):
            config.with_explorer(
                version=explorer_version,
                flash_mode=explorer_flash_mode,
                pro_mode=explorer_pro_mode,
            )

        if settings.ADB_HOST:
            config.with_adb_server(host=settings.ADB_HOST, port=settings.ADB_PORT)

        target_serial = (
            device_serial or settings.ADB_DEVICE_SERIAL or os.environ.get("ADB_DEVICE_SERIAL")
        )
        if not target_serial:
            try:
                from artemis.runtime import device_pool

                target_serial = device_pool.select_device()
            except Exception:
                target_serial = None

        if target_serial:
            from artemis.context import DevicePlatform

            config.for_device(DevicePlatform.ANDROID, target_serial)

        if graph_config_callbacks:
            config.with_graph_config_callbacks(graph_config_callbacks)

        agent: Agent | None = None
        try:
            record_attempt_manifest(
                trace_id=str(effective_sid),
                checkpoint="launch",
                llm_config=llm_config,
                run_id=run_id,
            )

            agent = Agent(config=config.build(), session_id=effective_sid)
            await agent.init(
                retry_count=int(os.getenv("ARTEMIS_HEALTH_RETRIES", 5)),
                retry_wait_seconds=int(os.getenv("ARTEMIS_HEALTH_DELAY", 2)),
            )

            task = agent.new_task(goal)
            if locked_app_package:
                task.with_locked_app_package(locked_app_package)
            if test_name:
                trace_path = traces_output_path_str or str(settings.TRACES_PATH)
                task.with_name(test_name).with_trace_recording(path=trace_path)
            if output_description:
                task.with_output_description(output_description)
            if profile:
                task.using_profile(profile)
            if app_path:
                task.with_app_path(Path(app_path))

            llm_result_path = os.getenv("RESULTS_OUTPUT_PATH", None)
            if llm_result_path:
                task.with_llm_output_saving(path=llm_result_path)

            result = await agent.run_task(request=task.build())
            if assertion_exit:
                if timing_report:
                    result = merge_timing_test_summary(
                        result,
                        timing_report,
                        serial=device_serial or "",
                        package=locked_app_package or "",
                        run_id=(run_id or "").strip(),
                        component=timing_component,
                        endpoint_identity=timing_endpoint,
                        runner_sha=timing_runner_sha,
                        case_pin=timing_case_pin,
                        app_pin=timing_app_pin,
                        state_pin=timing_state_pin,
                        expected_sha256=timing_sha256,
                        expected_runs=timing_runs,
                        expected_max_median_ms=timing_max_median_ms,
                        expected_max_p90_ms=timing_max_p90_ms,
                        baseline_report_path=timing_baseline_report,
                        baseline_sha256=timing_baseline_sha256,
                        baseline_app_pin=timing_baseline_app_pin,
                        max_median_ratio=timing_max_median_ratio,
                    )
                exit_code = native_assertion_exit_code(result)
                Console().print(f"ARTEMIS_ASSERTION_EXIT={exit_code}")
                if exit_code:
                    raise SystemExit(exit_code)
        finally:
            # Reconciliation runs regardless of task outcome (success, failed
            # status, exception, or cancellation) and before cleanup, so an
            # Agent.clean() failure (e.g. device disconnect) can never
            # suppress the reconciliation verdict -- mirrors
            # mcp_server.background.task_runner's finally-block ordering.
            reconcile_and_store_verdict(
                trace_id=str(effective_sid), checkpoint="launch", run_id=run_id
            )
            if agent is not None:
                try:
                    await agent.clean()
                except Exception as exc:
                    logger.error(f"Error cleaning agent: {exc}")
                    if assertion_exit:
                        raise  # a cleanup error after a nominal pass is not a clean PASS
    finally:
        # Restore whatever ARTEMIS_SESSION_ID held before this call so an
        # explicit session_id (or a generated fallback) never bleeds into a
        # later execute_task() call in the same process.
        if _prior_session_id_env is None:
            os.environ.pop("ARTEMIS_SESSION_ID", None)
        else:
            os.environ["ARTEMIS_SESSION_ID"] = _prior_session_id_env


def run_command(
    goal: GoalArgument,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            "-p",
            help="Execution profile ('flash' for fast reactive, 'pro' for full graph).",
        ),
    ] = "pro",
    locked_app_package: Annotated[
        str | None,
        typer.Option(
            "--locked-app",
            "-a",
            help="Optional Android package name to restrict the agent to.",
        ),
    ] = None,
    test_name: TestNameOption = None,
    traces_path: TracesPathOption = None,
    output_description: OutputDescriptionOption = None,
    with_video_recording_tools: VideoRecordingToolsOption = None,
    app_path: Annotated[
        str | None,
        typer.Option(
            "--app-path",
            help="Local APK path to install before starting the task.",
        ),
    ] = None,
    enable_planner_validation: Annotated[
        bool | None,
        typer.Option(
            "--enable-planner-validation/--disable-planner-validation",
            help="Enable or disable the advisory Planner review of task plan milestone edits (hint only, never rolled back).",
        ),
    ] = None,
    enable_committee: Annotated[
        bool | None,
        typer.Option(
            "--enable-committee/--disable-committee",
            help="Enable or disable Multi-Agent Committee council debate tool for Operator.",
        ),
    ] = None,
    enable_checker: Annotated[
        bool | None,
        typer.Option(
            "--enable-checker/--disable-checker",
            help="Enable or disable the Checker (plan checkpoint verification and exit final review).",
        ),
    ] = None,
    enable_step_summarizer: Annotated[
        bool | None,
        typer.Option(
            "--enable-step-summarizer/--disable-step-summarizer",
            help="Enable or disable Flash asynchronous objective visual step state summarizer.",
        ),
    ] = None,
    enable_outputter: Annotated[
        bool | None,
        typer.Option(
            "--enable-outputter/--disable-outputter",
            help="Enable or disable Outputter post-execution report and structured output synthesis.",
        ),
    ] = None,
    force_output_synthesis: Annotated[
        bool | None,
        typer.Option(
            "--force-output-synthesis/--no-force-output-synthesis",
            help="Force Outputter report synthesis even if no structured output schema is specified.",
        ),
    ] = None,
    explorer_version: Annotated[
        str | None,
        typer.Option(
            "--explorer-version",
            help=(
                "Fallback Explorer tier when no profile knob applies: 'flash' (one-shot"
                " detection), 'pro' (3-turn reasoning loop) or 'ultra' (8-turn loop with"
                " zoom, OCR and image processing)."
            ),
        ),
    ] = None,
    explorer_flash_mode: Annotated[
        str | None,
        typer.Option(
            "--explorer-flash-mode",
            help="Explorer tier behind ask_explorer under the Flash profile ('flash', 'pro', 'ultra').",
        ),
    ] = None,
    explorer_pro_mode: Annotated[
        str | None,
        typer.Option(
            "--explorer-pro-mode",
            help="Explorer tier behind ask_explorer under the Pro profile ('flash', 'pro', 'ultra').",
        ),
    ] = None,
    verification_level: Annotated[
        str | None,
        typer.Option(
            "--verification-level",
            help=(
                "Checker preset for the Pro profile: 'off' (no audit), 'final' (exit review"
                " only, the default), 'checkpoints' (every plan checkpoint + exit review),"
                " 'strict' (checkpoints with a larger repair budget; a failed assert halts)."
            ),
        ),
    ] = None,
    device_serial: Annotated[
        str | None,
        typer.Option(
            "--device-serial",
            "-s",
            help="Target specific Android device by serial number (e.g. emulator-5554).",
        ),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option(
            "--session-id",
            help="Canonical session UUID for trace and stream telemetry.",
        ),
    ] = None,
    run_id: Annotated[
        str | None,
        typer.Option(
            "--run-id",
            help=(
                "Gate 1 batch-grouping key for this attempt's manifest "
                "(defaults to the session id when omitted)."
            ),
        ),
    ] = None,
    standalone: Annotated[
        bool,
        typer.Option(
            "--standalone",
            help="Run in standalone embedded mode without auto-spawning the Artemis Daemon.",
        ),
    ] = False,
    assertion_exit: Annotated[
        bool,
        typer.Option(
            "--assertion-exit",
            help=(
                "Opt-in: exit 1 on a completed native assertion FAIL, 2 on missing or "
                "incomplete evidence. Requires --standalone, --profile pro, --device-serial and --locked-app."
            ),
        ),
    ] = False,
    timing_report: Annotated[
        str | None,
        typer.Option(
            "--timing-report",
            help=(
                "Optional path to a persisted cold_start_timing.json artifact to verify and "
                "fold into native --assertion-exit evaluation. Requires --assertion-exit and --run-id."
            ),
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_component: Annotated[
        str | None,
        typer.Option(
            "--timing-component",
            help="Expected component in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_endpoint: Annotated[
        str | None,
        typer.Option(
            "--timing-endpoint",
            help="Expected endpoint_identity in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_runner_sha: Annotated[
        str | None,
        typer.Option(
            "--timing-runner-sha",
            help="Expected pins.runner_sha in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_case_pin: Annotated[
        str | None,
        typer.Option(
            "--timing-case-pin",
            help="Expected pins.case_pin in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_app_pin: Annotated[
        str | None,
        typer.Option(
            "--timing-app-pin",
            help="Expected pins.app_pin in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_state_pin: Annotated[
        str | None,
        typer.Option(
            "--timing-state-pin",
            help="Expected pins.state_pin in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_sha256: Annotated[
        str | None,
        typer.Option(
            "--timing-sha256",
            help="Expected report_sha256 of --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_runs: Annotated[
        int | None,
        typer.Option(
            "--timing-runs",
            help="Expected parameters.requested_runs in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_max_median_ms: Annotated[
        float | None,
        typer.Option(
            "--timing-max-median-ms",
            help="Expected parameters.max_median_ms in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_max_p90_ms: Annotated[
        float | None,
        typer.Option(
            "--timing-max-p90-ms",
            help="Expected parameters.max_p90_ms in --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_baseline_report: Annotated[
        str | None,
        typer.Option(
            "--timing-baseline-report",
            help="Verified baseline cold_start_timing.json bound to --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_baseline_sha256: Annotated[
        str | None,
        typer.Option(
            "--timing-baseline-sha256",
            help="Expected baseline_report_sha256 bound to --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_baseline_app_pin: Annotated[
        str | None,
        typer.Option(
            "--timing-baseline-app-pin",
            help="Expected baseline_app_pin bound to --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    timing_max_median_ratio: Annotated[
        float | None,
        typer.Option(
            "--timing-max-median-ratio",
            help="Expected baseline-derived max_median_ratio bound to --timing-report.",
            rich_help_panel="Cold-Start Timing",
        ),
    ] = None,
    require_lease_handoff: Annotated[
        bool,
        typer.Option(
            "--require-lease-handoff",
            help=(
                "Fail closed before any device discovery, daemon dispatch, or UI execution "
                "unless ARTEMIS_DEVICE_LEASE_HANDOFF is present and bound to this live run "
                "and explicit --device-serial."
            ),
        ),
    ] = False,
) -> None:
    """Run an autonomous UI automation task on the connected Android device."""
    ensure_video_recording_available(with_video_recording_tools)

    console = Console()

    is_worker = (
        os.environ.get("ARTEMIS_TASK_WORKER") == "1"
        or os.environ.get("ARTEMIS_DEVICE_QUEUE_TICKET") is not None
    )
    is_standalone = standalone or os.environ.get("ARTEMIS_STANDALONE") == "1"
    timing_expectations = (
        timing_component,
        timing_endpoint,
        timing_runner_sha,
        timing_case_pin,
        timing_app_pin,
        timing_state_pin,
        timing_sha256,
        timing_runs,
        timing_max_median_ms,
        timing_max_p90_ms,
        timing_baseline_report,
        timing_baseline_sha256,
        timing_baseline_app_pin,
        timing_max_median_ratio,
    )
    if any(value is not None for value in timing_expectations) and not timing_report:
        raise typer.BadParameter("timing expectation flags require --timing-report")
    if timing_report and not assertion_exit:
        raise typer.BadParameter("--timing-report requires --assertion-exit")
    if timing_report and not (isinstance(run_id, str) and run_id.strip()):
        raise typer.BadParameter("--timing-report requires --run-id")
    if assertion_exit and (not is_standalone or is_worker):
        raise typer.BadParameter("--assertion-exit requires --standalone, not a daemon worker")
    if assertion_exit:
        try:
            require_native_scope(profile, device_serial, locked_app_package)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    if require_lease_handoff:
        if not is_standalone or is_worker:
            raise typer.BadParameter(
                "--require-lease-handoff requires --standalone, not daemon dispatch or a daemon worker"
            )
        if not device_serial or not str(device_serial).strip():
            raise typer.BadParameter("--require-lease-handoff requires --device-serial")
        try:
            validate_run_lease_handoff(
                serial=device_serial,
                require_lease_handoff=True,
                check_broker_status=True,
            )
        except SetupEvidenceConfigError as exc:
            raise typer.BadParameter(str(exc)) from exc
        except SetupEvidenceAuthorizationError as exc:
            console.print(f"[bold red]Lease authorization error:[/bold red] {exc}")
            if assertion_exit:
                console.print(f"ARTEMIS_ASSERTION_EXIT={EXIT_INCONCLUSIVE}")
            raise SystemExit(EXIT_INCONCLUSIVE) from exc

    # All platforms route through unified Artemis Daemon unless specifically configured as standalone
    if not is_worker and not is_standalone:
        try:
            import uuid
            from artemis.runtime import (
                ensure_daemon_running,
                submit_task_to_daemon,
                wait_for_daemon_task,
                stop_task_on_daemon,
            )

            console.print("[dim]Connecting to Artemis Daemon scheduler...[/dim]")
            is_running, base_url = ensure_daemon_running(timeout=8.0, wait_ready=True)
            if is_running and base_url:
                target_sid = session_id or str(uuid.uuid4())
                console.print(
                    f"[bold green]✓[/bold green] Artemis Daemon active at [cyan]{base_url}[/cyan]"
                )
                resp = submit_task_to_daemon(
                    goal=goal,
                    profile=profile or "pro",
                    device_serial=device_serial,
                    expected_output=output_description,
                    enable_outputter=enable_outputter,
                    locked_app_package=locked_app_package,
                    app_path=app_path,
                    session_id=target_sid,
                    ingress="cli",
                    run_id=run_id,
                    base_url=base_url,
                )
                if resp and resp.get("tasks"):
                    console.print(
                        f"[bold green]✓[/bold green] Task scheduled in unified queue (Session: [cyan]{target_sid}[/cyan])"
                    )
                    console.print(f"[dim]Live dashboard & replay: {base_url}[/dim]\n")

                    def on_status(sess_info):
                        st = sess_info.get("status")
                        if st == "queued":
                            console.print(
                                "[yellow]⏳ Task queued in scheduler, waiting for device...[/yellow]"
                            )
                        elif st == "running":
                            console.print("[green]▶ Task executing on mobile device...[/green]")

                    try:
                        final_res = wait_for_daemon_task(
                            target_sid,
                            base_url=base_url,
                            timeout=1800.0,
                            on_status_update=on_status,
                        )
                        final_st = final_res.get("status")
                        if final_st in ("completed", "success"):
                            console.print(
                                "\n[bold green]✅ Task completed successfully![/bold green]"
                            )
                            return
                        else:
                            err = final_res.get("error") or final_res.get("explanation") or ""
                            if final_st == "interrupted":
                                err = f"{final_res.get('interrupt_reason') or 'unknown'} {err}".strip()
                            console.print(f"\n[bold red]✖ Task {final_st}[/bold red]: {err}")
                            raise SystemExit(1)
                    except KeyboardInterrupt:
                        console.print("\n[yellow]Stopping task on Daemon...[/yellow]")
                        stop_task_on_daemon(target_sid, base_url=base_url)
                        console.print("[yellow]Task cancelled.[/yellow]")
                        raise SystemExit(130)
                else:
                    console.print(
                        "[yellow]Warning: Could not enqueue task to Daemon. Falling back to local execution...[/yellow]"
                    )
            else:
                console.print(
                    "[yellow]Warning: Artemis Daemon could not be started. Falling back to local execution...[/yellow]"
                )
        except SystemExit:
            raise
        except Exception as exc:
            logger.debug(f"Daemon dispatch error: {exc}")
            console.print(
                f"[yellow]Daemon routing notice: {exc}. Falling back to local execution...[/yellow]"
            )

    if not require_lease_handoff and not os.environ.get("ARTEMIS_DEVICE_LEASE_HANDOFF"):
        adb_client = None
        try:
            if EndpointTransport.adb_binary():
                adb_client = EndpointTransport.shared(None).client()
        except Exception as exc:
            # Optional cosmetic device-status display; run continues without it.
            logger.debug(f"Could not create ADB client for device status display: {exc}")

        display_device_status(console, adb_client=adb_client)

    cancelled = False
    original_sigterm = None
    try:
        if hasattr(signal, "SIGTERM"):
            original_sigterm = signal.signal(
                signal.SIGTERM, lambda s, f: (_ for _ in ()).throw(KeyboardInterrupt())
            )
    except (ValueError, OSError, RuntimeError):
        # Not the main thread or platform does not support SIGTERM handlers;
        # run proceeds without the graceful-cancel hook.
        pass

    try:
        asyncio.run(
            execute_task(
                goal=goal,
                device_serial=device_serial,
                session_id=session_id,
                locked_app_package=locked_app_package,
                test_name=test_name,
                traces_output_path_str=traces_path,
                output_description=output_description,
                video_recording_tools_enabled=with_video_recording_tools,
                profile=profile,
                app_path=app_path,
                enable_planner_validation=enable_planner_validation,
                enable_committee=enable_committee,
                enable_checker=enable_checker,
                enable_step_summarizer=enable_step_summarizer,
                enable_outputter=enable_outputter,
                force_output_synthesis=force_output_synthesis,
                explorer_version=explorer_version,
                explorer_flash_mode=explorer_flash_mode,
                explorer_pro_mode=explorer_pro_mode,
                verification_level=verification_level,
                run_id=run_id,
                assertion_exit=assertion_exit,
                timing_report=timing_report,
                timing_component=timing_component,
                timing_endpoint=timing_endpoint,
                timing_runner_sha=timing_runner_sha,
                timing_case_pin=timing_case_pin,
                timing_app_pin=timing_app_pin,
                timing_state_pin=timing_state_pin,
                timing_sha256=timing_sha256,
                timing_runs=timing_runs,
                timing_max_median_ms=timing_max_median_ms,
                timing_max_p90_ms=timing_max_p90_ms,
                timing_baseline_report=timing_baseline_report,
                timing_baseline_sha256=timing_baseline_sha256,
                timing_baseline_app_pin=timing_baseline_app_pin,
                timing_max_median_ratio=timing_max_median_ratio,
                require_lease_handoff=require_lease_handoff,
            )
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        # KeyboardInterrupt: Ctrl+C / SIGTERM. CancelledError: the daemon asked
        # this worker to stop through a cancel marker and the Agent cancelled
        # its own task so the recording and trace could be finalized.
        cancelled = True
    except SetupEvidenceConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except SetupEvidenceAuthorizationError as exc:
        console.print(f"[bold red]Lease authorization error:[/bold red] {exc}")
        if assertion_exit:
            console.print(f"ARTEMIS_ASSERTION_EXIT={EXIT_INCONCLUSIVE}")
        raise SystemExit(EXIT_INCONCLUSIVE) from exc
    except Exception as e:
        err_msg = str(e)
        if "API_KEY" in err_msg or "requires" in err_msg:
            console.print()
            console.print(
                Panel(
                    f"[bold red]✖ Authentication Error:[/bold red] {err_msg}\n\n"
                    "💡 [bold cyan]Quick Fix:[/bold cyan] Run [bold green]artemis init[/bold green] to configure your API key in 10 seconds,\n"
                    "or add [bold]GEMINI_API_KEY=your_key[/bold] to [dim].env[/dim].",
                    title="Missing API Key",
                    expand=False,
                )
            )
            console.print()
            raise SystemExit(1)
        else:
            console.print(f"[bold red]Task execution failed:[/bold red] {e}")
            raise
    finally:
        try:
            if original_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, original_sigterm)
        except (ValueError, OSError, RuntimeError):
            # Best-effort restore of the previous handler on the way out.
            pass
        if cancelled:
            raise SystemExit(130)
