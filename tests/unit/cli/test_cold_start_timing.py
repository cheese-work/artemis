"""Host-only unit tests for Artemis cold-start timing integration (CHE-11641).

Uses injected EndpointTransport / DeviceExecutionLock test doubles only.
Every physical phone measurement remains NOT-RUN here.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click import unstyle
from typer.testing import CliRunner

from artemis.interfaces.cli.assertion_exit import (
    EXIT_ASSERTION_FAIL,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    merge_timing_test_summary,
    native_assertion_exit_code,
)
from artemis.interfaces.cli.commands import run as run_module
from artemis.interfaces.cli.main import app
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbEndpoint
from artemis.runtime.cold_start_timing import (
    MEDIAN_METHOD,
    P90_METHOD,
    SCHEMA_VERSION,
    ColdStartAuthorizationError,
    ColdStartConfigError,
    compute_timing_stats,
    measure_cold_start,
    parse_total_time_ms,
    verify_cold_start_report,
)
from artemis.runtime.device_lock import DeviceBusyError
from artemis.runtime.endpoint_transport import EndpointTransport

from tests.unit.cli.test_run_command_gate1 import _fake_llm_config

SERIAL = "2285349f38057ece"
PACKAGE = "com.aster.browser.private.vpn.adblock"
COMPONENT = (
    "com.aster.browser.private.vpn.adblock/"
    "com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity"
)


def _ok_am_stdout(total_ms: int, *, launch_state: str = "COLD") -> str:
    return (
        f"Stopping: {PACKAGE}\n"
        f"Starting: Intent {{ cmp={COMPONENT} }}\n"
        "Status: ok\n"
        f"LaunchState: {launch_state}\n"
        f"Activity: {COMPONENT}\n"
        f"TotalTime: {total_ms}\n"
        f"WaitTime: {total_ms + 15}\n"
        "Complete\n"
    )


class _FakeTransport:
    """In-memory EndpointTransport double that enforces device_policy.authorize."""

    def __init__(self, responses: list[subprocess.CompletedProcess | Exception]) -> None:
        self.endpoint = AdbEndpoint.local()
        self._responses = list(responses)
        self.calls: list[tuple[list[str], dict]] = []

    def run(self, arguments, **kwargs) -> subprocess.CompletedProcess:
        device_policy.authorize(arguments)
        self.calls.append((list(arguments), dict(kwargs)))
        if not self._responses:
            raise AssertionError("Unexpected extra transport.run call")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["adb"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _fake_lock(
    *, acquire_error: Exception | None = None, handoff_results: list[bool] | None = None
):
    lock = MagicMock()
    lock.acquire = MagicMock(side_effect=acquire_error)
    lock.release = MagicMock()
    if handoff_results is None:
        lock.validate_handoff = MagicMock(return_value=True)
    else:
        lock.validate_handoff = MagicMock(side_effect=list(handoff_results))
    return lock


# ---------------------------------------------------------------------------
# Parser & statistics contract
# ---------------------------------------------------------------------------


def test_parse_total_time_valid_single_row():
    ms, err = parse_total_time_ms(_ok_am_stdout(1234), "", 0)
    assert ms == 1234
    assert err is None


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "expected_prefix"),
    [
        (_ok_am_stdout(500), "", 1, "nonzero_exit:1"),
        (
            f"Starting: Intent {{ cmp={COMPONENT} }}\n"
            "Error type 3\nError: Activity class does not exist.\nTotalTime: 100\n",
            "",
            0,
            "launch_error",
        ),
        (
            f"Starting: Intent {{ cmp={COMPONENT} }}\n"
            "Warning: Activity not started, intent has been delivered to currently running top-most instance.\n"
            "TotalTime: 120\n",
            "",
            0,
            "activity_not_started",
        ),
        ("Status: ok\nComplete\n", "", 0, "missing_total_time"),
        ("Status: ok\nTotalTime: 100\nTotalTime: 200\nComplete\n", "", 0, "duplicate_total_time"),
        ("Status: ok\nTotalTime: abc\nComplete\n", "", 0, "malformed_total_time"),
        ("Status: ok\nTotalTime: -5\nComplete\n", "", 0, "malformed_total_time"),
        ("Status: ok\nTotalTime: 0\nComplete\n", "", 0, "malformed_total_time"),
        ("Status: ok\nTotalTime: 12.5\nComplete\n", "", 0, "malformed_total_time"),
        (_ok_am_stdout(400, launch_state="WARM"), "", 0, "non_cold_launch_state"),
        ("Status: timeout\nTotalTime: 400\nComplete\n", "", 0, "non_ok_status"),
    ],
)
def test_parse_total_time_rejects_invalid_outputs(stdout, stderr, returncode, expected_prefix):
    ms, err = parse_total_time_ms(stdout, stderr, returncode)
    assert ms is None
    assert err is not None
    assert err.startswith(expected_prefix)


def test_compute_timing_stats_declared_methods():
    values = [1000, 1100, 1200, 1300, 1400, 1500, 1600, 1700, 1800, 2500]
    stats = compute_timing_stats(values)
    assert MEDIAN_METHOD == "standard_midpoint"
    assert P90_METHOD == "nearest_rank"
    assert stats["min_ms"] == 1000
    assert stats["max_ms"] == 2500
    assert stats["median_ms"] == 1450.0
    assert stats["p90_ms"] == 1800


# ---------------------------------------------------------------------------
# Argument & shell-injection rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("serial", ""),
        ("serial", "  "),
        ("serial", "-s evil"),
        ("serial", "abc; rm -rf /"),
        ("package", "notapackage"),
        ("package", "com.example;id"),
        ("component", f"{PACKAGE}/.onboarding.AsterSplashActivity"),  # leading dot forbidden
        ("component", "com.other.app/com.other.app.MainActivity"),  # package mismatch
        ("component", f"{COMPONENT} && id"),  # shell injection
        ("component", f"{COMPONENT}\nid"),  # newline injection
        ("runs", 0),
        ("runs", True),
        ("timeout_seconds", 0),
        ("timeout_seconds", -1.0),
    ],
)
def test_measure_rejects_malformed_or_shell_fragment_arguments(tmp_path, field, bad_value):
    kwargs = {
        "serial": SERIAL,
        "package": PACKAGE,
        "component": COMPONENT,
        "runs": 10,
        "timeout_seconds": 15.0,
        "output_dir": tmp_path,
        "run_id": "run-bad-arg",
        "session_id": "sid-bad-arg",
        "transport": _FakeTransport([]),
        "lock": _fake_lock(),
    }
    kwargs[field] = bad_value
    with pytest.raises(ColdStartConfigError):
        measure_cold_start(**kwargs)


# ---------------------------------------------------------------------------
# Ten valid starts, report integrity, and native assertion PASS / FAIL
# ---------------------------------------------------------------------------


def test_ten_valid_starts_emit_verified_report_and_pass(tmp_path):
    samples = [920, 880, 910, 950, 900, 930, 890, 940, 960, 1100]
    transport = _FakeTransport([_completed(_ok_am_stdout(v)) for v in samples])
    lock = _fake_lock()

    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=10,
        timeout_seconds=20.0,
        output_dir=tmp_path,
        run_id="run-pass-1",
        session_id="sid-pass-1",
        case_pin="case-r2:deadbeef",
        app_pin="2fe72130d0682e821624c8ea2f2348f278b0281cba3486f1c8e86876a70f32fa",
        transport=transport,
        lock=lock,
    )

    assert len(transport.calls) == 10
    for argv, call_kwargs in transport.calls:
        assert argv == ["-s", SERIAL, "shell", "am", "start", "-W", "-S", "-n", COMPONENT]
        assert call_kwargs["timeout"] == 20.0

    lock.acquire.assert_called_once()
    lock.release.assert_called_once()

    report_path = Path(outcome["report_path"])
    assert report_path.is_file()
    assert (tmp_path / "run_outcome.json").is_file()

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["operation"] == "am_start_cold_timing"
    assert report["serial"] == SERIAL
    assert report["package"] == PACKAGE
    assert report["component"] == COMPONENT
    assert report["units"] == "ms"
    assert report["median_method"] == "standard_midpoint"
    assert report["p90_method"] == "nearest_rank"
    assert len(report["rows"]) == 10
    assert report["summary"]["status"] == "passed"
    assert report["summary"]["valid_rows"] == 10
    assert report["summary"]["failed_rows"] == 0
    assert report["summary"]["median_ms"] == 925.0
    assert report["summary"]["p90_ms"] == 960
    assert report["pins"]["case_pin"] == "case-r2:deadbeef"
    assert (
        report["pins"]["app_pin"]
        == "2fe72130d0682e821624c8ea2f2348f278b0281cba3486f1c8e86876a70f32fa"
    )
    assert native_assertion_exit_code(outcome) == EXIT_PASS

    verified = verify_cold_start_report(
        report_path, serial=SERIAL, package=PACKAGE, component=COMPONENT, run_id="run-pass-1"
    )
    assert native_assertion_exit_code({"test_summary": verified["test_summary"]}) == EXIT_PASS


def test_negative_control_threshold_failure_exits_assertion_fail(tmp_path):
    samples = [900 + i * 10 for i in range(10)]
    transport = _FakeTransport([_completed(_ok_am_stdout(v)) for v in samples])
    lock = _fake_lock()

    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=10,
        timeout_seconds=20.0,
        output_dir=tmp_path,
        run_id="run-neg-1",
        session_id="sid-neg-1",
        max_median_ms=100.0,
        transport=transport,
        lock=lock,
    )

    assert outcome["report"]["summary"]["valid_rows"] == 10
    assert outcome["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(outcome) == EXIT_ASSERTION_FAIL


def test_timeout_or_malformed_row_never_invents_value_and_fails(tmp_path):
    responses: list[subprocess.CompletedProcess | Exception] = [
        _completed(_ok_am_stdout(900)),
        subprocess.TimeoutExpired(cmd=["adb"], timeout=5.0, output="partial", stderr="timed out"),
        _completed("Status: ok\nTotalTime: 910\nTotalTime: 920\nComplete\n"),
        *[_completed(_ok_am_stdout(905)) for _ in range(7)],
    ]
    transport = _FakeTransport(responses)
    lock = _fake_lock()

    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=10,
        timeout_seconds=5.0,
        output_dir=tmp_path,
        run_id="run-fail-rows",
        session_id="sid-fail-rows",
        transport=transport,
        lock=lock,
    )

    report = outcome["report"]
    assert report["summary"]["valid_rows"] == 8
    assert report["summary"]["failed_rows"] == 2
    assert report["summary"]["median_ms"] is None
    assert report["summary"]["p90_ms"] is None
    assert report["rows"][1]["timed_out"] is True
    assert report["rows"][1]["total_time_ms"] is None
    assert report["rows"][1]["failure_reason"] == "timeout"
    assert report["rows"][2]["total_time_ms"] is None
    assert report["rows"][2]["failure_reason"] == "duplicate_total_time"
    assert native_assertion_exit_code(outcome) == EXIT_ASSERTION_FAIL


# ---------------------------------------------------------------------------
# Authorization, broker lease handoff & restricted-device policy
# ---------------------------------------------------------------------------


def test_missing_or_denied_lease_refuses_before_adb(tmp_path):
    transport = _FakeTransport([_completed(_ok_am_stdout(900))])
    lock = _fake_lock(acquire_error=DeviceBusyError("Device busy or missing grant"))

    with pytest.raises(ColdStartAuthorizationError, match="Device busy"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=1,
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id="run-denied",
            session_id="sid-denied",
            transport=transport,
            lock=lock,
        )

    assert transport.calls == []
    lock.release.assert_called_once()


def test_require_lease_handoff_refuses_missing_env(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    transport = _FakeTransport([])
    lock = _fake_lock()

    with pytest.raises(ColdStartAuthorizationError, match="ARTEMIS_DEVICE_LEASE_HANDOFF"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=1,
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id="run-no-handoff",
            session_id="sid-no-handoff",
            require_lease_handoff=True,
            transport=transport,
            lock=lock,
        )
    assert transport.calls == []


def test_stale_lease_handoff_mid_run_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", json.dumps({"lease_id": "l-1"}))
    transport = _FakeTransport([_completed(_ok_am_stdout(900)), _completed(_ok_am_stdout(910))])
    lock = _fake_lock(handoff_results=[True, False])

    with pytest.raises(ColdStartAuthorizationError, match="no longer admitted"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=2,
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id="run-stale-handoff",
            session_id="sid-stale-handoff",
            require_lease_handoff=True,
            transport=transport,
            lock=lock,
        )

    assert len(transport.calls) == 1
    lock.release.assert_called_once()


def test_restricted_device_refuses_stop_flag_without_widening_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv(device_policy.ENV_DEVICE_POLICY, "1")
    monkeypatch.setenv(device_policy.ENV_RESTRICTED_SERIALS, "500c592")
    transport = _FakeTransport([_completed(_ok_am_stdout(900))])
    lock = _fake_lock()

    try:
        with pytest.raises(ColdStartAuthorizationError, match="device_policy_denied"):
            measure_cold_start(
                serial="500c592",
                package=PACKAGE,
                component=COMPONENT,
                runs=1,
                timeout_seconds=10.0,
                output_dir=tmp_path,
                run_id="run-restricted",
                session_id="sid-restricted",
                transport=transport,
                lock=lock,
            )
    finally:
        device_policy.reset()

    assert transport.calls == []
    assert (tmp_path / "command_receipt.json").is_file()
    lock.release.assert_called_once()


# ---------------------------------------------------------------------------
# Report verification fail-closed (missing, tampered, mismatched)
# ---------------------------------------------------------------------------


def test_verify_report_fails_closed_on_missing_tampered_or_mismatched(tmp_path):
    samples = [900 + i for i in range(10)]
    transport = _FakeTransport([_completed(_ok_am_stdout(v)) for v in samples])
    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=10,
        timeout_seconds=10.0,
        output_dir=tmp_path,
        run_id="run-verify",
        session_id="sid-verify",
        transport=transport,
        lock=_fake_lock(),
    )
    report_path = Path(outcome["report_path"])

    # Missing file
    with pytest.raises(ValueError, match="unreadable|missing|not found"):
        verify_cold_start_report(
            tmp_path / "nope.json", serial=SERIAL, package=PACKAGE, run_id="run-verify"
        )

    # Wrong serial / wrong package / missing or wrong run_id
    with pytest.raises(ValueError, match="serial"):
        verify_cold_start_report(
            report_path, serial="other-serial", package=PACKAGE, run_id="run-verify"
        )
    with pytest.raises(ValueError, match="package"):
        verify_cold_start_report(
            report_path, serial=SERIAL, package="com.other.pkg", run_id="run-verify"
        )
    with pytest.raises(ValueError, match="run_id"):
        verify_cold_start_report(report_path, serial=SERIAL, package=PACKAGE, run_id="wrong-run-id")
    with pytest.raises(ValueError, match="run_id"):
        verify_cold_start_report(report_path, serial=SERIAL, package=PACKAGE, run_id="")
    with pytest.raises(ValueError, match="run_id"):
        verify_cold_start_report(report_path, serial=SERIAL, package=PACKAGE, run_id="   ")
    none_run_id: object = None
    with pytest.raises(ValueError, match="run_id"):
        verify_cold_start_report(report_path, serial=SERIAL, package=PACKAGE, run_id=none_run_id)

    # Tampered summary breaks SHA-256 integrity
    data = json.loads(report_path.read_text(encoding="utf-8"))
    data["summary"]["median_ms"] = 1.0
    report_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="sha256|integrity"):
        verify_cold_start_report(report_path, serial=SERIAL, package=PACKAGE, run_id="run-verify")


def test_merge_timing_test_summary_fails_closed_separate_from_llm_prose(tmp_path):
    # Even if LLM prose claims PASS or tries to spoof test_summary, missing report -> INCONCLUSIVE
    spoofed = {
        "result": "PASS median 50ms",
        "test_summary": {
            "task_status": "completed",
            "passed": 1,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        },
    }
    merged = merge_timing_test_summary(
        spoofed,
        tmp_path / "missing.json",
        serial=SERIAL,
        package=PACKAGE,
        run_id="run-missing",
    )
    assert native_assertion_exit_code(merged) == EXIT_INCONCLUSIVE


def test_merge_timing_test_summary_requires_matching_run_id(tmp_path):
    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=1,
        timeout_seconds=10.0,
        output_dir=tmp_path,
        run_id="old-run",
        session_id="sid-old",
        transport=_FakeTransport([_completed(_ok_am_stdout(900))]),
        lock=_fake_lock(),
    )
    base = {
        "test_summary": {
            "task_status": "completed",
            "passed": 1,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        }
    }
    # Omitted, blank, or mismatched run_id must fail closed (never reuse an older passing report).
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(base, outcome["report_path"], serial=SERIAL, package=PACKAGE)
        )
        == EXIT_INCONCLUSIVE
    )
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(
                base, outcome["report_path"], serial=SERIAL, package=PACKAGE, run_id="   "
            )
        )
        == EXIT_INCONCLUSIVE
    )
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(
                base, outcome["report_path"], serial=SERIAL, package=PACKAGE, run_id="new-run"
            )
        )
        == EXIT_INCONCLUSIVE
    )
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(
                base, outcome["report_path"], serial=SERIAL, package=PACKAGE, run_id="old-run"
            )
        )
        == EXIT_PASS
    )


def test_denied_measurement_clears_stale_artifacts_in_reused_output_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=1,
        timeout_seconds=10.0,
        output_dir=tmp_path,
        run_id="old-run",
        session_id="sid-old",
        transport=_FakeTransport([_completed(_ok_am_stdout(900))]),
        lock=_fake_lock(),
    )
    report_path = Path(outcome["report_path"])
    run_outcome_path = tmp_path / "run_outcome.json"
    assert report_path.is_file()
    assert run_outcome_path.is_file()

    # Reusing output_dir for a denied measurement must clear prior passing artifacts.
    with pytest.raises(ColdStartAuthorizationError, match="ARTEMIS_DEVICE_LEASE_HANDOFF"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=1,
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id="new-run",
            session_id="sid-new",
            require_lease_handoff=True,
            transport=_FakeTransport([]),
            lock=_fake_lock(),
        )

    assert not report_path.exists()
    assert not run_outcome_path.exists()

    base = {
        "test_summary": {
            "task_status": "completed",
            "passed": 1,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        }
    }
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(
                base, report_path, serial=SERIAL, package=PACKAGE, run_id="old-run"
            )
        )
        == EXIT_INCONCLUSIVE
    )


def test_cleanup_failure_clears_new_artifacts(tmp_path, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise OSError("receipt write failed")

    monkeypatch.setattr(device_policy, "finish_run", _boom)
    with pytest.raises(OSError, match="receipt write failed"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=1,
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id="run-cleanup-fail",
            session_id="sid-cleanup-fail",
            transport=_FakeTransport([_completed(_ok_am_stdout(900))]),
            lock=_fake_lock(),
        )
    assert not (tmp_path / "cold_start_timing.json").exists()
    assert not (tmp_path / "run_outcome.json").exists()


# ---------------------------------------------------------------------------
# CLI integration: `artemis cold-start` & `artemis run --timing-report`
# ---------------------------------------------------------------------------


def test_cli_cold_start_pass_and_fail_exit_codes(tmp_path):
    samples = [800 + i * 10 for i in range(10)]
    transport_ok = _FakeTransport([_completed(_ok_am_stdout(v)) for v in samples])

    with (
        patch(
            "artemis.runtime.cold_start_timing.EndpointTransport.current",
            return_value=transport_ok,
        ),
        patch("artemis.runtime.cold_start_timing.DeviceExecutionLock", return_value=_fake_lock()),
    ):
        res_ok = CliRunner().invoke(
            app,
            [
                "cold-start",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "-c",
                COMPONENT,
                "--runs",
                "10",
                "--output-dir",
                str(tmp_path / "pass"),
            ],
        )
    assert res_ok.exit_code == EXIT_PASS
    assert "ARTEMIS_ASSERTION_EXIT=0" in unstyle(res_ok.output)

    transport_fail = _FakeTransport([_completed(_ok_am_stdout(v)) for v in samples])
    with (
        patch(
            "artemis.runtime.cold_start_timing.EndpointTransport.current",
            return_value=transport_fail,
        ),
        patch("artemis.runtime.cold_start_timing.DeviceExecutionLock", return_value=_fake_lock()),
    ):
        res_fail = CliRunner().invoke(
            app,
            [
                "cold-start",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "-c",
                COMPONENT,
                "--runs",
                "10",
                "--max-median-ms",
                "50",
                "--output-dir",
                str(tmp_path / "fail"),
            ],
        )
    assert res_fail.exit_code == EXIT_ASSERTION_FAIL
    assert "ARTEMIS_ASSERTION_EXIT=1" in unstyle(res_fail.output)


def test_cli_cold_start_rejects_chat_session_before_device_access(tmp_path):
    with patch.object(EndpointTransport, "current") as current_transport:
        res = CliRunner().invoke(
            app,
            [
                "cold-start",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "-c",
                COMPONENT,
                "--output-dir",
                str(tmp_path),
            ],
            env={"ARTEMIS_CHAT_SESSION_ID": "chat-1"},
        )
    assert res.exit_code != 0
    current_transport.assert_not_called()


def test_cli_run_with_timing_report_requires_valid_verified_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(run_module.settings, "GOOGLE_API_KEY", "fake-test-key")
    # Create a real verified timing report first
    samples = [900 + i * 5 for i in range(10)]
    outcome = measure_cold_start(
        serial=SERIAL,
        package=PACKAGE,
        component=COMPONENT,
        runs=10,
        timeout_seconds=10.0,
        output_dir=tmp_path,
        run_id="run-cli-1",
        session_id="sid-cli-1",
        transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in samples]),
        lock=_fake_lock(),
    )
    report_path = outcome["report_path"]

    agent = MagicMock()
    agent.init = AsyncMock()
    agent.run_task = AsyncMock(
        return_value={
            "test_summary": {
                "task_status": "completed",
                "passed": 1,
                "failed": 0,
                "inconclusive": 0,
                "unchecked": 0,
                "retired": 0,
                "failed_items": [],
                "retired_items": [],
            }
        }
    )
    agent.clean = AsyncMock()

    with (
        patch.object(run_module, "initialize_llm_config", return_value=_fake_llm_config()),
        patch.object(run_module, "Agent", return_value=agent),
        patch.object(run_module, "record_attempt_manifest"),
        patch.object(run_module, "reconcile_and_store_verdict"),
        patch.object(run_module, "display_device_status"),
    ):
        res_ok = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "--assertion-exit",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "--run-id",
                "run-cli-1",
                "--timing-report",
                str(report_path),
            ],
        )
        assert res_ok.exit_code == EXIT_PASS

        # Wrong serial in run invocation against the report fails closed (exit 2)
        res_mismatch = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "--assertion-exit",
                "-s",
                "different-serial",
                "-a",
                PACKAGE,
                "--run-id",
                "run-cli-1",
                "--timing-report",
                str(report_path),
            ],
        )
        assert res_mismatch.exit_code == EXIT_INCONCLUSIVE

        # --timing-report without --run-id is rejected before agent execution
        agent.run_task.reset_mock()
        res_no_run_id = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "--assertion-exit",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "--timing-report",
                str(report_path),
            ],
        )
        assert res_no_run_id.exit_code != 0
        assert "run-id" in unstyle(res_no_run_id.output)
        agent.run_task.assert_not_called()

        # Mismatched --run-id against the report fails closed (exit 2)
        res_wrong_run_id = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "--assertion-exit",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "--run-id",
                "other-run-id",
                "--timing-report",
                str(report_path),
            ],
        )
        assert res_wrong_run_id.exit_code == EXIT_INCONCLUSIVE

        # --timing-report without --assertion-exit is rejected before execution
        res_no_assert = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "--timing-report",
                str(report_path),
            ],
        )
        assert res_no_assert.exit_code != 0
        assert "assertion-exit" in unstyle(res_no_assert.output)


# ---------------------------------------------------------------------------
# Caller-expected identity pins & baseline-derived threshold binding (CHE-11709)
# ---------------------------------------------------------------------------


def _rehash_report(report_path: Path, mutate) -> dict:
    from artemis.runtime.cold_start_timing import _canonical_report_sha256

    data = json.loads(report_path.read_text(encoding="utf-8"))
    mutate(data)
    data["report_sha256"] = _canonical_report_sha256(data)
    report_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return data


def _make_base_report(
    tmp_path: Path,
    *,
    samples: list[int] | None = None,
    serial: str = SERIAL,
    run_id: str = "run-base-1",
    case_pin: str = "sha256:case-r2",
    app_pin: str = "sha256:base-apk",
    state_pin: str | None = "s9-api28-clean-install",
    runner_sha: str = "28204260fa582579db3835dbb17541077734d5e8",
    endpoint: AdbEndpoint | None = None,
) -> dict:
    rows = samples if samples is not None else [955 + i * 10 for i in range(10)]  # median 1000.0
    transport = _FakeTransport([_completed(_ok_am_stdout(v)) for v in rows])
    if endpoint is not None:
        transport.endpoint = endpoint
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value=runner_sha,
    ):
        return measure_cold_start(
            serial=serial,
            package=PACKAGE,
            component=COMPONENT,
            runs=len(rows),
            timeout_seconds=10.0,
            output_dir=tmp_path,
            run_id=run_id,
            session_id=f"sid-{run_id}",
            case_pin=case_pin,
            app_pin=app_pin,
            state_pin=state_pin,
            transport=transport,
            lock=_fake_lock(),
        )


def test_verify_enforces_caller_expected_identity_and_method(tmp_path):
    base = _make_base_report(tmp_path / "base")
    report_path = Path(base["report_path"])
    expected_sha = base["report_sha256"]

    verified = verify_cold_start_report(
        report_path,
        serial=SERIAL,
        package=PACKAGE,
        run_id="run-base-1",
        component=COMPONENT,
        endpoint_identity=AdbEndpoint.local().identity,
        runner_sha="28204260fa582579db3835dbb17541077734d5e8",
        case_pin="sha256:case-r2",
        app_pin="sha256:base-apk",
        state_pin="s9-api28-clean-install",
        expected_sha256=expected_sha,
        expected_runs=10,
    )
    assert verified["report_sha256"] == expected_sha

    for kwargs, match_text in (
        ({"component": f"{PACKAGE}/com.other.OtherActivity"}, "component"),
        ({"endpoint_identity": "tcp:127.0.0.1:5038"}, "endpoint_identity"),
        ({"runner_sha": "0000000000000000000000000000000000000000"}, "runner_sha"),
        ({"case_pin": "sha256:wrong-case"}, "case_pin"),
        ({"app_pin": "sha256:wrong-apk"}, "app_pin"),
        ({"state_pin": "wrong-state"}, "state_pin"),
        ({"expected_sha256": "0" * 64}, "report_sha256"),
        ({"expected_runs": 5}, "requested_runs"),
        ({"expected_max_median_ms": 500.0}, "max_median_ms"),
    ):
        with pytest.raises(ValueError, match=match_text):
            verify_cold_start_report(
                report_path,
                serial=SERIAL,
                package=PACKAGE,
                run_id="run-base-1",
                **kwargs,
            )

    # Counterfeit method change (even with recomputed SHA-256) must fail closed
    tampered = tmp_path / "bad_method.json"
    tampered.write_text(report_path.read_text(encoding="utf-8"), encoding="utf-8")
    _rehash_report(tampered, lambda d: d.__setitem__("median_method", "mean"))
    with pytest.raises(ValueError, match="median_method"):
        verify_cold_start_report(tampered, serial=SERIAL, package=PACKAGE, run_id="run-base-1")


def test_paired_base_and_fix_derive_median_ceiling_pass_and_fail(tmp_path):
    base = _make_base_report(
        tmp_path / "base",
        samples=[880, 890, 900, 910, 920, 930, 940, 950, 960, 970],  # median = 925.0
    )
    assert base["report"]["summary"]["median_ms"] == 925.0

    # Fix median = 735.0 <= 0.8 * 925.0 = 740.0 -> PASS
    fix_pass_samples = [700, 710, 720, 730, 730, 740, 750, 760, 770, 780]
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        fix_pass = measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=10,
            timeout_seconds=10.0,
            output_dir=tmp_path / "fix-pass",
            run_id="run-fix-pass",
            session_id="sid-fix-pass",
            case_pin="sha256:case-r2",
            app_pin="sha256:fix-apk",
            state_pin="s9-api28-clean-install",
            baseline_report=base["report_path"],
            max_median_ratio=0.8,
            baseline_sha256=base["report_sha256"],
            baseline_app_pin="sha256:base-apk",
            transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in fix_pass_samples]),
            lock=_fake_lock(),
        )
    assert fix_pass["report"]["parameters"]["max_median_ms"] == 740.0
    assert fix_pass["report"]["baseline_binding"] == {
        "baseline_report_sha256": base["report_sha256"],
        "baseline_run_id": "run-base-1",
        "baseline_app_pin": "sha256:base-apk",
        "baseline_median_ms": 925.0,
        "max_median_ratio": 0.8,
        "derived_max_median_ms": 740.0,
        "units": "ms",
        "median_method": "standard_midpoint",
        "p90_method": "nearest_rank",
        "requested_runs": 10,
    }
    assert native_assertion_exit_code(fix_pass) == EXIT_PASS

    # Paired verification succeeds with exact expected identity & baseline
    verify_cold_start_report(
        fix_pass["report_path"],
        serial=SERIAL,
        package=PACKAGE,
        run_id="run-fix-pass",
        component=COMPONENT,
        endpoint_identity=AdbEndpoint.local().identity,
        runner_sha="28204260fa582579db3835dbb17541077734d5e8",
        case_pin="sha256:case-r2",
        app_pin="sha256:fix-apk",
        state_pin="s9-api28-clean-install",
        expected_runs=10,
        baseline_report_path=base["report_path"],
        baseline_sha256=base["report_sha256"],
        baseline_app_pin="sha256:base-apk",
        max_median_ratio=0.8,
    )

    # Fix median = 750.0 > 740.0 -> completed assertion FAIL (exit 1)
    fix_fail_samples = [710, 720, 730, 740, 745, 755, 760, 770, 780, 790]
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        fix_fail = measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=10,
            timeout_seconds=10.0,
            output_dir=tmp_path / "fix-fail",
            run_id="run-fix-fail",
            session_id="sid-fix-fail",
            case_pin="sha256:case-r2",
            app_pin="sha256:fix-apk",
            state_pin="s9-api28-clean-install",
            baseline_report=base["report_path"],
            max_median_ratio=0.8,
            baseline_sha256=base["report_sha256"],
            baseline_app_pin="sha256:base-apk",
            transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in fix_fail_samples]),
            lock=_fake_lock(),
        )
    assert fix_fail["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(fix_fail) == EXIT_ASSERTION_FAIL


def test_baseline_mismatches_substitution_and_bad_derived_threshold_fail_closed(tmp_path):
    base = _make_base_report(tmp_path / "base")
    other_base = _make_base_report(
        tmp_path / "other_base",
        samples=[1400 + i * 10 for i in range(10)],
        run_id="run-base-other",
        app_pin="sha256:other-base-apk",
    )

    # 1. Conflicting flags rejected before ADB
    transport = _FakeTransport([])
    with pytest.raises(ColdStartConfigError, match="max_median_ratio"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            output_dir=tmp_path / "bad1",
            run_id="run-bad1",
            baseline_report=base["report_path"],
            transport=transport,
            lock=_fake_lock(),
        )
    with pytest.raises(ColdStartConfigError, match="max_median_ms"):
        measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            output_dir=tmp_path / "bad2",
            run_id="run-bad2",
            baseline_report=base["report_path"],
            max_median_ratio=0.8,
            max_median_ms=800.0,
            transport=transport,
            lock=_fake_lock(),
        )

    # 2. Mismatched phone / state / runner / self-run / substituted baseline refused BEFORE ADB
    for label, overrides, match_text in (
        ("wrong_phone", {"serial": "other-phone-serial"}, "serial"),
        ("wrong_state", {"state_pin": "different-state"}, "state_pin"),
        ("self_run", {"run_id": "run-base-1"}, "run_id"),
        ("substituted_sha", {"baseline_sha256": other_base["report_sha256"]}, "report_sha256"),
        ("substituted_app", {"baseline_app_pin": "sha256:other-base-apk"}, "app_pin"),
    ):
        call_transport = _FakeTransport([])
        kwargs = {
            "serial": SERIAL,
            "package": PACKAGE,
            "component": COMPONENT,
            "runs": 10,
            "timeout_seconds": 10.0,
            "output_dir": tmp_path / label,
            "run_id": f"run-{label}",
            "session_id": f"sid-{label}",
            "case_pin": "sha256:case-r2",
            "app_pin": "sha256:fix-apk",
            "state_pin": "s9-api28-clean-install",
            "baseline_report": base["report_path"],
            "max_median_ratio": 0.8,
            "transport": call_transport,
            "lock": _fake_lock(),
        }
        kwargs.update(overrides)
        with patch(
            "artemis.runtime.cold_start_timing._resolve_runner_sha",
            return_value="28204260fa582579db3835dbb17541077734d5e8",
        ):
            with pytest.raises(ColdStartConfigError, match=match_text):
                measure_cold_start(**kwargs)
        assert call_transport.calls == []

    # 3. Consumer verifier rejects substituted baseline, missing binding, and wrong derived ceiling
    fix_samples = [700 + i * 5 for i in range(10)]
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        fix_ok = measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=10,
            timeout_seconds=10.0,
            output_dir=tmp_path / "fix-ok",
            run_id="run-fix-ok",
            session_id="sid-fix-ok",
            case_pin="sha256:case-r2",
            app_pin="sha256:fix-apk",
            state_pin="s9-api28-clean-install",
            baseline_report=base["report_path"],
            max_median_ratio=0.8,
            transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in fix_samples]),
            lock=_fake_lock(),
        )
    fix_path = Path(fix_ok["report_path"])

    # Substituted baseline file passed to consumer verifier
    with pytest.raises(ValueError, match="baseline"):
        verify_cold_start_report(
            fix_path,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-fix-ok",
            baseline_report_path=other_base["report_path"],
            max_median_ratio=0.8,
        )

    # Report without baseline_binding fails closed when caller requires baseline verification
    with pytest.raises(ValueError, match="baseline_binding"):
        verify_cold_start_report(
            base["report_path"],
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-base-1",
            baseline_report_path=other_base["report_path"],
            max_median_ratio=0.8,
        )

    # Counterfeit derived ceiling (re-hashed report with inflated max_median_ms and matching assertions) fails closed
    inflated = tmp_path / "inflated_fix.json"
    inflated.write_text(fix_path.read_text(encoding="utf-8"), encoding="utf-8")

    def _inflate(doc):
        from artemis.runtime.cold_start_timing import _evaluate_assertions

        doc["parameters"]["max_median_ms"] = 999.0
        doc["baseline_binding"]["derived_max_median_ms"] = 999.0
        doc["assertions"], doc["test_summary"] = _evaluate_assertions(
            requested_runs=10,
            valid_values=fix_samples,
            failed_rows=0,
            stats=doc["summary"],
            max_median_ms=999.0,
            max_p90_ms=None,
        )

    _rehash_report(inflated, _inflate)
    with pytest.raises(ValueError, match="derived_max_median_ms|max_median_ms"):
        verify_cold_start_report(
            inflated,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-fix-ok",
            baseline_report_path=base["report_path"],
            max_median_ratio=0.8,
        )


def test_contradictory_rehashed_status_and_failed_baseline_fail_closed(tmp_path):
    # Produce a genuinely failed baseline report (valid rows, but fails max_median_ms).
    failed_samples = [1000, 1000]
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        failed_base = measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=2,
            timeout_seconds=10.0,
            output_dir=tmp_path / "failed-base",
            run_id="run-failed-base",
            session_id="sid-failed-base",
            case_pin="sha256:case-r2",
            app_pin="sha256:base-apk",
            state_pin="s9-api28-clean-install",
            max_median_ms=1.0,
            transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in failed_samples]),
            lock=_fake_lock(),
        )
    failed_base_path = Path(failed_base["report_path"])
    assert failed_base["report"]["summary"]["status"] == "failed"
    assert failed_base["report"]["test_summary"]["failed"] == 1

    # Legitimately failed report still verifies as a completed assertion FAIL (exit 1).
    verified_failed = verify_cold_start_report(
        failed_base_path,
        serial=SERIAL,
        package=PACKAGE,
        run_id="run-failed-base",
    )
    assert native_assertion_exit_code({"test_summary": verified_failed["test_summary"]}) == (
        EXIT_ASSERTION_FAIL
    )

    # Legitimately failed baseline is rejected before ADB.
    transport_failed = _FakeTransport([])
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        with pytest.raises(ColdStartConfigError, match="did not pass"):
            measure_cold_start(
                serial=SERIAL,
                package=PACKAGE,
                component=COMPONENT,
                runs=2,
                timeout_seconds=10.0,
                output_dir=tmp_path / "fix-from-failed",
                run_id="run-fix-from-failed",
                case_pin="sha256:case-r2",
                state_pin="s9-api28-clean-install",
                baseline_report=failed_base_path,
                max_median_ratio=0.8,
                transport=transport_failed,
                lock=_fake_lock(),
            )
    assert transport_failed.calls == []

    # Rehashed contradictory report (summary.status="passed" with recomputed failed=1)
    # must be rejected everywhere: direct verifier, merge_timing_test_summary, and baseline pairing.
    contradictory = tmp_path / "contradictory_base.json"
    contradictory.write_text(failed_base_path.read_text(encoding="utf-8"), encoding="utf-8")
    _rehash_report(contradictory, lambda doc: doc["summary"].__setitem__("status", "passed"))

    with pytest.raises(ValueError, match="summary\\.status|status"):
        verify_cold_start_report(
            contradictory,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-failed-base",
        )

    base_ui_pass = {
        "test_summary": {
            "task_status": "completed",
            "passed": 1,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "failed_items": [],
            "retired_items": [],
        }
    }
    assert (
        native_assertion_exit_code(
            merge_timing_test_summary(
                base_ui_pass,
                contradictory,
                serial=SERIAL,
                package=PACKAGE,
                run_id="run-failed-base",
            )
        )
        == EXIT_INCONCLUSIVE
    )

    transport_contradictory = _FakeTransport([])
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        with pytest.raises(ColdStartConfigError, match="summary\\.status|status"):
            measure_cold_start(
                serial=SERIAL,
                package=PACKAGE,
                component=COMPONENT,
                runs=2,
                timeout_seconds=10.0,
                output_dir=tmp_path / "fix-from-contradictory",
                run_id="run-fix-from-contradictory",
                case_pin="sha256:case-r2",
                state_pin="s9-api28-clean-install",
                baseline_report=contradictory,
                max_median_ratio=0.8,
                transport=transport_contradictory,
                lock=_fake_lock(),
            )
    assert transport_contradictory.calls == []

    # Rehashed contradictory assertions list must also fail closed.
    bad_assertions = tmp_path / "bad_assertions.json"
    bad_assertions.write_text(failed_base_path.read_text(encoding="utf-8"), encoding="utf-8")
    _rehash_report(
        bad_assertions, lambda doc: doc["assertions"][-1].__setitem__("status", "passed")
    )
    with pytest.raises(ValueError, match="assertions"):
        verify_cold_start_report(
            bad_assertions,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-failed-base",
        )

    # Reverse contradiction (passing assertions with summary.status="failed") also fails closed.
    passing_base = _make_base_report(tmp_path / "passing-base", samples=[1000, 1000])
    flipped_pass = tmp_path / "flipped_pass.json"
    flipped_pass.write_text(
        Path(passing_base["report_path"]).read_text(encoding="utf-8"), encoding="utf-8"
    )
    _rehash_report(flipped_pass, lambda doc: doc["summary"].__setitem__("status", "failed"))
    with pytest.raises(ValueError, match="summary\\.status"):
        verify_cold_start_report(
            flipped_pass,
            serial=SERIAL,
            package=PACKAGE,
            run_id="run-base-1",
        )


def test_cli_run_enforces_expected_identity_and_paired_baseline_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(run_module.settings, "GOOGLE_API_KEY", "fake-test-key")
    base = _make_base_report(tmp_path / "base")
    fix_samples = [700 + i * 5 for i in range(10)]
    with patch(
        "artemis.runtime.cold_start_timing._resolve_runner_sha",
        return_value="28204260fa582579db3835dbb17541077734d5e8",
    ):
        fix = measure_cold_start(
            serial=SERIAL,
            package=PACKAGE,
            component=COMPONENT,
            runs=10,
            timeout_seconds=10.0,
            output_dir=tmp_path / "fix",
            run_id="run-fix-cli",
            session_id="sid-fix-cli",
            case_pin="sha256:case-r2",
            app_pin="sha256:fix-apk",
            state_pin="s9-api28-clean-install",
            baseline_report=base["report_path"],
            max_median_ratio=0.8,
            baseline_sha256=base["report_sha256"],
            baseline_app_pin="sha256:base-apk",
            transport=_FakeTransport([_completed(_ok_am_stdout(v)) for v in fix_samples]),
            lock=_fake_lock(),
        )

    agent = MagicMock()
    agent.init = AsyncMock()
    agent.run_task = AsyncMock(
        return_value={
            "test_summary": {
                "task_status": "completed",
                "passed": 1,
                "failed": 0,
                "inconclusive": 0,
                "unchecked": 0,
                "retired": 0,
                "failed_items": [],
                "retired_items": [],
            }
        }
    )
    agent.clean = AsyncMock()

    common_args = [
        "run",
        "verify first screen",
        "--standalone",
        "--assertion-exit",
        "-s",
        SERIAL,
        "-a",
        PACKAGE,
        "--run-id",
        "run-fix-cli",
        "--timing-report",
        str(fix["report_path"]),
        "--timing-component",
        COMPONENT,
        "--timing-endpoint",
        AdbEndpoint.local().identity,
        "--timing-runner-sha",
        "28204260fa582579db3835dbb17541077734d5e8",
        "--timing-case-pin",
        "sha256:case-r2",
        "--timing-app-pin",
        "sha256:fix-apk",
        "--timing-state-pin",
        "s9-api28-clean-install",
        "--timing-sha256",
        fix["report_sha256"],
        "--timing-runs",
        "10",
        "--timing-baseline-report",
        str(base["report_path"]),
        "--timing-baseline-sha256",
        base["report_sha256"],
        "--timing-baseline-app-pin",
        "sha256:base-apk",
        "--timing-max-median-ratio",
        "0.8",
    ]

    with (
        patch.object(run_module, "initialize_llm_config", return_value=_fake_llm_config()),
        patch.object(run_module, "Agent", return_value=agent),
        patch.object(run_module, "record_attempt_manifest"),
        patch.object(run_module, "reconcile_and_store_verdict"),
        patch.object(run_module, "display_device_status"),
    ):
        res_ok = CliRunner().invoke(app, common_args)
        assert res_ok.exit_code == EXIT_PASS

        # Wrong expected app_pin fails closed (exit 2)
        bad_app_args = list(common_args)
        bad_app_args[bad_app_args.index("sha256:fix-apk")] = "sha256:wrong-fix-apk"
        res_bad_app = CliRunner().invoke(app, bad_app_args)
        assert res_bad_app.exit_code == EXIT_INCONCLUSIVE

        # Timing expectation flag without --timing-report rejected before Agent
        agent.run_task.reset_mock()
        res_orphan = CliRunner().invoke(
            app,
            [
                "run",
                "verify first screen",
                "--standalone",
                "--assertion-exit",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "--run-id",
                "run-fix-cli",
                "--timing-case-pin",
                "sha256:case-r2",
            ],
        )
        assert res_orphan.exit_code != 0
        agent.run_task.assert_not_called()


def test_cli_cold_start_baseline_report_flag_derives_threshold(tmp_path):
    base = _make_base_report(tmp_path / "base")  # median = 1000.0 -> 0.8 * 1000 = 800.0
    fix_samples = [720 + i * 5 for i in range(10)]  # median = 742.5 <= 800.0
    transport = _FakeTransport([_completed(_ok_am_stdout(v)) for v in fix_samples])

    with (
        patch(
            "artemis.runtime.cold_start_timing.EndpointTransport.current", return_value=transport
        ),
        patch("artemis.runtime.cold_start_timing.DeviceExecutionLock", return_value=_fake_lock()),
        patch(
            "artemis.runtime.cold_start_timing._resolve_runner_sha",
            return_value="28204260fa582579db3835dbb17541077734d5e8",
        ),
    ):
        res = CliRunner().invoke(
            app,
            [
                "cold-start",
                "-s",
                SERIAL,
                "-a",
                PACKAGE,
                "-c",
                COMPONENT,
                "--runs",
                "10",
                "--run-id",
                "run-cli-fix-paired",
                "--case-pin",
                "sha256:case-r2",
                "--app-pin",
                "sha256:fix-apk",
                "--state-pin",
                "s9-api28-clean-install",
                "--baseline-report",
                str(base["report_path"]),
                "--baseline-sha256",
                base["report_sha256"],
                "--baseline-app-pin",
                "sha256:base-apk",
                "--max-median-ratio",
                "0.8",
                "--output-dir",
                str(tmp_path / "fix-cli"),
            ],
        )
    assert res.exit_code == EXIT_PASS
    assert "ARTEMIS_ASSERTION_EXIT=0" in unstyle(res.output)
    saved = json.loads(
        (tmp_path / "fix-cli" / "cold_start_timing.json").read_text(encoding="utf-8")
    )
    assert saved["baseline_binding"]["derived_max_median_ms"] == 800.0
    assert saved["parameters"]["max_median_ms"] == 800.0
