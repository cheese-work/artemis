"""Opt-in native assertion-exit contract (CHE-3645).

Maps the native ``test_summary`` returned by ``Agent.run_task`` to a process
exit code. Fail closed: only complete, well-formed native evidence yields 0
(PASS) or 1 (completed assertion FAIL); anything else is ``EXIT_INCONCLUSIVE``.
2 also collides with CLI usage errors; both are non-success.
"""

import os

EXIT_PASS = 0
EXIT_ASSERTION_FAIL = 1
EXIT_INCONCLUSIVE = 2

_COUNTERS = ("passed", "failed", "inconclusive", "unchecked", "retired")


def _valid_failed_item(item) -> bool:
    return (
        isinstance(item, dict)
        and item.get("kind") in ("assert", "verify")
        and all(isinstance(item.get(k), str) and item[k].strip() for k in ("item_text", "evidence"))
    )


def native_assertion_exit_code(result) -> int:
    summary = result.get("test_summary") if isinstance(result, dict) else None
    if not isinstance(summary, dict) or summary.get("task_status") != "completed":
        return EXIT_INCONCLUSIVE
    if any(type(summary.get(name)) is not int or summary[name] < 0 for name in _COUNTERS):
        return EXIT_INCONCLUSIVE
    if summary["inconclusive"] or summary["unchecked"] or summary["retired"]:
        return EXIT_INCONCLUSIVE
    if summary.get("retired_items") != []:
        return EXIT_INCONCLUSIVE
    failed_items = summary.get("failed_items")
    if (
        not isinstance(failed_items, list)
        or len(failed_items) != summary["failed"]
        or not all(map(_valid_failed_item, failed_items))
    ):
        return EXIT_INCONCLUSIVE
    if summary["failed"]:
        return EXIT_ASSERTION_FAIL
    return EXIT_PASS if summary["passed"] > 0 else EXIT_INCONCLUSIVE


def require_native_scope(profile, device_serial, locked_app_package) -> None:
    """Reject unsupported invocations before any device discovery or Agent creation.

    Only the graph ('pro') profile attaches native evidence; the flash runner
    returns model tool-call arguments as its report, which a model could use to
    supply a PASS summary.
    """
    if str(profile).lower() != "pro":
        raise ValueError("assertion-exit requires --profile pro")
    if not all(isinstance(v, str) and v.strip() for v in (device_serial, locked_app_package)):
        raise ValueError("assertion-exit requires explicit device_serial and locked_app_package")
    if os.getenv("ARTEMIS_CHAT_SESSION_ID"):
        # The chat-session worker returns before the native exit mapping.
        raise ValueError("assertion-exit does not support chat sessions")


def merge_timing_test_summary(
    result,
    timing_report_path,
    *,
    serial: str,
    package: str,
    run_id: str | None = None,
    component: str | None = None,
    endpoint_identity: str | None = None,
    runner_sha: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    state_pin: str | None = None,
    expected_sha256: str | None = None,
    expected_runs: int | None = None,
    expected_max_median_ms: float | None = None,
    expected_max_p90_ms: float | None = None,
    baseline_report_path=None,
    baseline_sha256: str | None = None,
    baseline_app_pin: str | None = None,
    max_median_ratio: float | None = None,
) -> dict:
    """Fold a verified host cold-start timing report into a native ``test_summary``.

    Fail closed: a missing, unreadable, tampered, or mismatched timing report
    (including an omitted, blank, or mismatched ``run_id`` or any caller-declared
    expected identity or baseline binding mismatch) produces an inconclusive
    native summary regardless of any LLM output or caller-supplied ``test_summary``.
    """
    from artemis.runtime.cold_start_timing import verify_cold_start_report

    try:
        verified = verify_cold_start_report(
            timing_report_path,
            serial=serial,
            package=package,
            run_id=run_id if isinstance(run_id, str) else "",
            component=component,
            endpoint_identity=endpoint_identity,
            runner_sha=runner_sha,
            case_pin=case_pin,
            app_pin=app_pin,
            state_pin=state_pin,
            expected_sha256=expected_sha256,
            expected_runs=expected_runs,
            expected_max_median_ms=expected_max_median_ms,
            expected_max_p90_ms=expected_max_p90_ms,
            baseline_report_path=baseline_report_path,
            baseline_sha256=baseline_sha256,
            baseline_app_pin=baseline_app_pin,
            max_median_ratio=max_median_ratio,
        )
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {
            "test_summary": {
                "task_status": "inconclusive",
                "passed": 0,
                "failed": 0,
                "inconclusive": 1,
                "unchecked": 0,
                "retired": 0,
                "failed_items": [],
                "retired_items": [],
                "timing_error": str(exc),
            }
        }

    timing_summary = verified["test_summary"]
    base_summary = result.get("test_summary") if isinstance(result, dict) else None
    if native_assertion_exit_code(result) == EXIT_INCONCLUSIVE or not isinstance(
        base_summary, dict
    ):
        return {
            "test_summary": {
                "task_status": "inconclusive",
                "passed": 0,
                "failed": 0,
                "inconclusive": 1,
                "unchecked": 0,
                "retired": 0,
                "failed_items": [],
                "retired_items": [],
                "timing_error": "Native UI test_summary missing or incomplete.",
            }
        }

    merged_summary = {
        "task_status": (
            "completed"
            if base_summary.get("task_status") == "completed"
            and timing_summary.get("task_status") == "completed"
            else "inconclusive"
        ),
        "passed": base_summary["passed"] + timing_summary["passed"],
        "failed": base_summary["failed"] + timing_summary["failed"],
        "inconclusive": base_summary["inconclusive"] + timing_summary["inconclusive"],
        "unchecked": base_summary["unchecked"] + timing_summary["unchecked"],
        "retired": base_summary["retired"] + timing_summary["retired"],
        "failed_items": [*base_summary["failed_items"], *timing_summary["failed_items"]],
        "retired_items": [*base_summary["retired_items"], *timing_summary["retired_items"]],
    }
    merged = dict(result) if isinstance(result, dict) else {}
    merged["test_summary"] = merged_summary
    merged["timing_report_sha256"] = verified["report_sha256"]
    return merged
