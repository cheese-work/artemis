"""Regression checks for the E1a v16 evidence adapter."""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "qualification/tools/e1a_ledger_exit_v16.py"
IDS = (
    "E1A_H1_LISTENER_DELTA",
    "E1A_H2_HOST_LIFETIME",
    "E1A_H3_CALLBACK_BOUNDARY",
    "E1A_CTL_H1_UNRELATED_UPDATE",
    "E1A_CTL_H2_PARENT_TRANSITION",
    "E1A_CTL_H3_BANDWIDTH_ONLY",
    "E1A_CTL_H3_GENUINE_CHANGE",
)
POSITIVE = IDS[:3]
EXPECTED = {
    "session_id": "session-1",
    "run_id": "run-1",
    "candidate_sha256": "c" * 64,
    "apk_sha256": "a" * 64,
}


def fixture(root):
    obs, artifacts = {}, {}
    for item in IDS:
        value = {"status": "observed", "artifact": f"{item}.json"}
        if item == POSITIVE[0]:
            value["checkpoints"] = [
                {
                    "updates": n,
                    "global_layout_listener_count": 0 if n < 1000 else 2,
                    "scroll_listener_count": 0 if n < 1000 else 2,
                    "settled": True,
                    "route_id": "route-1",
                    "ad_id": "ad-1",
                    "view_id": "view-1",
                    "observer_id": "observer-1",
                    "lifecycle_counts": {
                        "bind": max(1, n),
                        "create": max(1, n),
                        "attach": max(1, n),
                        "detach": max(1, n),
                        "release": max(1, n),
                    },
                }
                for n in (0, 10, 100, 1000)
            ]
        elif item == POSITIVE[1]:
            value.update(
                host_events=[
                    {
                        "stage": "ready",
                        "host_id": "host-a",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-a",
                        "event": "attach",
                        "monotonic_ms": 0,
                    },
                    {
                        "stage": "running",
                        "host_id": "host-b",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-b",
                        "event": "attach",
                        "monotonic_ms": 50,
                    },
                    {
                        "stage": "running",
                        "host_id": "host-a",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-a",
                        "event": "detach",
                        "monotonic_ms": 100,
                    },
                    {
                        "stage": "complete",
                        "host_id": "host-b",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-b",
                        "event": "release",
                        "monotonic_ms": 200,
                    },
                    {
                        "stage": "rerun",
                        "host_id": "host-b",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-b",
                        "event": "attach",
                        "monotonic_ms": 220,
                    },
                    {
                        "stage": "rerun",
                        "host_id": "host-b",
                        "parent_owner": "parent-a",
                        "parent_id": "parent-1",
                        "view_id": "view-b",
                        "event": "release",
                        "monotonic_ms": 250,
                    },
                ]
            )
            value.update(
                clock_samples=[
                    {"host_ms": 0, "device_ms": 0},
                    {"host_ms": 1000, "device_ms": 1002},
                ],
                transition_hosts=["host-a", "host-b"],
                transition_window_ms=20,
                transition_overlap_ms=50,
                clock_uncertainty_ms=2,
            )
        elif item == POSITIVE[2]:
            value.update(
                callback_before_render=True,
                render_after_callback=True,
                callback_signature="callback-1",
                filter_result="accepted",
                downstream_emission="emitted",
                visible_state="updated",
                comparator_sha256="b" * 64,
                comparator_callback_signature="callback-1",
            )
        elif item == "E1A_CTL_H1_UNRELATED_UPDATE":
            value.update(
                control_complete=True,
                updates=10,
                expected_updates=10,
                route_id="route-1",
                ad_id="ad-1",
                view_id="view-1",
                observer_id="observer-1",
            )
        elif item == "E1A_CTL_H2_PARENT_TRANSITION":
            value.update(
                control_complete=True,
                expected_parent_change=False,
                host_events=obs[POSITIVE[1]]["host_events"],
            )
        elif item == "E1A_CTL_H3_BANDWIDTH_ONLY":
            value.update(
                changed_fields=["bandwidth"],
                input_signature="net:bandwidth-only:fixture",
                stimulus_sha256="d" * 64,
                filter_result="ignored",
                downstream_emission="none",
                visible_state="unchanged",
            )
        elif item == "E1A_CTL_H3_GENUINE_CHANGE":
            value.update(
                transport_signature="transport:changed",
                validation_loss_signature="validation-loss:changed",
                transport_sha256="f" * 64,
                validation_loss_sha256="e" * 64,
                filter_result="accepted",
                downstream_emission="emitted",
                visible_state="updated",
            )
        payload = {**EXPECTED, "assertion_id": item, "observation": value}
        path = root / value["artifact"]
        path.write_text(json.dumps(payload), encoding="utf-8")
        artifacts[item] = {
            "path": path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        obs[item] = value
    rows = [
        {
            "attempt_id": "final#1",
            "kind": "assert",
            "item_text": item,
            "status": "passed",
            "evidence": f"{artifacts[item]['path']}#sha256={artifacts[item]['sha256']}",
        }
        for item in IDS
    ]
    ledger = root / "check_ledger.jsonl"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    outcome = {
        **EXPECTED,
        "task_status": "completed",
        "checker_items": rows,
        "tests": {
            "passed": 7,
            "failed": 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "retired_items": [],
        },
    }
    outcome_path = root / "run_outcome.json"
    outcome_path.write_text(json.dumps(outcome), encoding="utf-8")
    artifacts["ledger"] = {
        "path": ledger.name,
        "sha256": hashlib.sha256(ledger.read_bytes()).hexdigest(),
    }
    artifacts["run_outcome"] = {
        "path": outcome_path.name,
        "sha256": hashlib.sha256(outcome_path.read_bytes()).hexdigest(),
    }
    manifest = {
        **EXPECTED,
        "schema": "e1a-observation-v16",
        "complete": True,
        "mode": "measurement",
        "fault": None,
        "ledger_sha256": artifacts["ledger"]["sha256"],
        "run_outcome_sha256": artifacts["run_outcome"]["sha256"],
        "artifacts": artifacts,
        "observations": obs,
        "hypothesis_results": {
            POSITIVE[0]: "supported",
            POSITIVE[1]: "supported",
            POSITIVE[2]: "supported",
        },
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return ledger, outcome_path, manifest_path, rows, outcome, manifest


def invoke(root, files, *args, expected=EXPECTED):
    ledger, outcome_path, manifest_path = files[:3]
    proc = subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            "--ledger",
            str(ledger),
            "--run-outcome",
            str(outcome_path),
            "--observation-manifest",
            str(manifest_path),
            "--evidence-root",
            str(root),
            "--expected-session-id",
            expected["session_id"],
            "--expected-run-id",
            expected["run_id"],
            "--expected-candidate-sha256",
            expected["candidate_sha256"],
            "--expected-apk-sha256",
            expected["apk_sha256"],
            "--expected-comparator-sha256",
            "b" * 64,
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc


def rewrite(root, files, rows=None, outcome=None, manifest=None):
    ledger, outcome_path, manifest_path, old_rows, old_outcome, old_manifest = files
    rows, outcome, manifest = rows or old_rows, outcome or old_outcome, manifest or old_manifest
    for item in IDS:
        artifact = manifest["artifacts"][item]
        payload_path = root / artifact["path"]
        payload = {**EXPECTED, "assertion_id": item, "observation": manifest["observations"][item]}
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        artifact["sha256"] = hashlib.sha256(payload_path.read_bytes()).hexdigest()
        for row in rows:
            if row.get("item_text") == item:
                row["evidence"] = f"{artifact['path']}#sha256={artifact['sha256']}"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    outcome["checker_items"] = rows
    pairs = {}
    for row in rows:
        pairs.setdefault((row["kind"], row["item_text"]), []).append(row)
    statuses = {}
    for pair, records in pairs.items():
        vals = [row["status"] for row in records]
        statuses[pair] = (
            "failed"
            if pair[0] == "assert" and "failed" in vals
            else next(
                (
                    value
                    for value in reversed(vals)
                    if value in {"passed", "failed", "inconclusive"}
                ),
                "unchecked",
            )
        )
    counts = {
        key: sum(value == key for value in statuses.values())
        for key in ("passed", "failed", "inconclusive", "unchecked")
    }
    outcome["tests"] = {**counts, "retired": 0, "retired_items": []}
    outcome_path.write_text(json.dumps(outcome), encoding="utf-8")
    manifest["ledger_sha256"] = hashlib.sha256(ledger.read_bytes()).hexdigest()
    manifest["run_outcome_sha256"] = hashlib.sha256(outcome_path.read_bytes()).hexdigest()
    manifest["artifacts"]["ledger"]["sha256"] = manifest["ledger_sha256"]
    manifest["artifacts"]["run_outcome"]["sha256"] = manifest["run_outcome_sha256"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return ledger, outcome_path, manifest_path, rows, outcome, manifest


def test_complete_assertion_failure_is_native_failed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"][POSITIVE[0]]["checkpoints"][1]["ad_id"] = "changed-ad"
        files[3][0]["status"] = "failed"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 1, result.stdout


def test_flat_listener_hypothesis_is_valid_diagnostic_pass():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        obs = files[5]["observations"][POSITIVE[0]]
        for checkpoint in obs["checkpoints"]:
            checkpoint["global_layout_listener_count"] = 0
            checkpoint["scroll_listener_count"] = 0
        files[5]["hypothesis_results"][POSITIVE[0]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 0, result.stdout


def test_stable_h2_ownership_is_a_valid_rejected_hypothesis():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        template = observation["host_events"][0]
        events = []
        for stage, action, at_ms in (
            ("ready", "attach", 0),
            ("running", "detach", 40),
            ("complete", "release", 41),
            ("rerun", "attach", 220),
            ("rerun", "release", 250),
        ):
            event = template.copy()
            event.update(
                host_id="host-a", view_id="view-a", stage=stage, event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation["host_events"] = events
        observation["transition_hosts"] = ["host-a"]
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["expected_parent_change"] = False
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = observation[
            "host_events"
        ]
        for event in events:
            event.update(parent_owner="parent-a", parent_id="parent-1", view_id="view-a")
        observation["transition_window_ms"] = 180
        observation["transition_overlap_ms"] = 0
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[1]] == "rejected"


def test_h3_rejected_hypothesis_is_still_a_complete_measurement():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[2]]
        observation.update(
            callback_before_render=False,
            render_after_callback=True,
            callback_signature="other-callback",
        )
        files[5]["hypothesis_results"][POSITIVE[2]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[2]] == "rejected"


def test_h2_parent_ownership_transition_is_a_supported_measurement():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        events = files[5]["observations"][POSITIVE[1]]["host_events"]
        events[1]["parent_owner"] = "different-parent"
        events[3]["parent_owner"] = "different-parent"
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["expected_parent_change"] = True
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[1]] == "supported"


def test_h1_control_identity_change_fails_and_lifecycle_regression_is_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"]["E1A_CTL_H1_UNRELATED_UPDATE"]["view_id"] = "other-view"
        files[3][3]["status"] = "failed"
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 1
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"][POSITIVE[0]]["checkpoints"][2]["lifecycle_counts"]["attach"] = 0
        files[3][0]["status"] = "inconclusive"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 2


def test_independent_identity_and_artifact_integrity_fail_closed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        assert invoke(root, files, expected={**EXPECTED, "run_id": "foreign"}).returncode == 2
        assert invoke(root, files, "--expected-comparator-sha256", "c" * 64).returncode == 2
        artifact = root / files[5]["artifacts"][IDS[0]]["path"]
        artifact.write_text("{}", encoding="utf-8")
        assert invoke(root, files).returncode == 2


def test_native_prior_attempts_count_and_verify_rows_are_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        rows = files[3] + [
            {
                "attempt_id": "cp-1#1",
                "kind": "assert",
                "item_text": IDS[0],
                "status": "failed",
                "evidence": "superseded attempt",
            },
            {
                "attempt_id": "cp-1#2",
                "kind": "verify",
                "item_text": IDS[0],
                "status": "failed",
                "evidence": "verify failure",
            },
            {
                "attempt_id": "cp-1#2",
                "kind": "verify",
                "item_text": IDS[0],
                "status": "passed",
                "evidence": "verify repaired",
            },
        ]
        outcome = files[4]
        outcome["checker_items"] = rows
        outcome["tests"].update(passed=6, failed=1)
        files = rewrite(root, files, rows=rows, outcome=outcome)
        result = invoke(root, files)
        assert result.returncode == 2, result.stdout


def test_malformed_direct_inputs_return_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        from importlib.util import module_from_spec, spec_from_file_location

        spec = spec_from_file_location("e1a_v16", ADAPTER)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        for value in (None, [], {"invalid": object()}):
            result = module.evaluate(
                value,
                files[1],
                files[2],
                evidence_root=root,
                expected=EXPECTED,
                expected_comparator_sha256="b" * 64,
            )
            assert result[1] == 2


def test_unknown_manifest_fields_and_missing_measurements_fail_closed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        manifest = files[5]
        manifest["unreviewed_claim"] = True
        files = rewrite(root, files, manifest=manifest)
        assert invoke(root, files).returncode == 2
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        del files[5]["observations"][POSITIVE[0]]["checkpoints"]
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_qualification_fields_are_rejected_in_measurement_mode():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        assert invoke(root, files, "--token", "E1A_CTL_H1_UNRELATED_UPDATE").returncode == 2
        files[5]["fault"] = {"purpose": "qualification_deliberate_assertion_failure"}
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_native_incomplete_unknown_unchecked_and_counter_mismatch_fail_closed():
    mutations = (
        (lambda rows, outcome, manifest: rows.pop(), 2),
        (lambda rows, outcome, manifest: rows[0].update(status="unchecked"), 2),
        (lambda rows, outcome, manifest: rows[0].update(item_text="planner-only"), 2),
        (lambda rows, outcome, manifest: outcome.update(task_status="partial"), 2),
        (lambda rows, outcome, manifest: manifest.update(hypothesis_results={}), 2),
    )
    for mutate, expected_code in mutations:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = fixture(root)
            rows, outcome, manifest = files[3], files[4], files[5]
            mutate(rows, outcome, manifest)
            files = rewrite(root, files, rows=rows, outcome=outcome, manifest=manifest)
            assert invoke(root, files).returncode == expected_code
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[4]["tests"]["passed"] = 6
        files[1].write_text(json.dumps(files[4]), encoding="utf-8")
        files[5]["run_outcome_sha256"] = hashlib.sha256(files[1].read_bytes()).hexdigest()
        files[5]["artifacts"]["run_outcome"]["sha256"] = files[5]["run_outcome_sha256"]
        files[2].write_text(json.dumps(files[5]), encoding="utf-8")
        assert invoke(root, files).returncode == 2


def test_bad_negative_control_fault_does_not_qualify():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        token = "E1A_CTL_H1_UNRELATED_UPDATE"
        files[5]["observations"][token].update(
            updates=10, expected_updates=10, stimulus_sha256="d" * 64
        )
        files[5].update(
            mode="negative-control",
            fault={
                "token": token,
                "purpose": "qualification_deliberate_assertion_failure",
                "stimulus_sha256": "d" * 64,
                "expected_updates": 10,
                "actual_updates": 11,
            },
        )
        rows = files[3]
        rows[3]["status"] = "failed"
        outcome = files[4]
        files = rewrite(root, files, rows=rows, outcome=outcome, manifest=files[5])
        result = invoke(
            root,
            files,
            "--expect",
            "negative-control",
            "--token",
            token,
            "--expected-fault-sha256",
            "d" * 64,
        )
        assert result.returncode == 2, result.stdout
        assert json.loads(result.stdout)["reason"] == "observation_fields_unknown_or_missing"


def test_negative_control_requires_purpose_bound_control_token():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        token = "E1A_CTL_H1_UNRELATED_UPDATE"
        stimulus = json.dumps(
            {
                "purpose": "qualification_deliberate_assertion_failure",
                "token": token,
                "updates": list(range(11)),
            }
        )
        stimulus_sha = hashlib.sha256(stimulus.encode()).hexdigest()
        files[5]["observations"][token].update(
            updates=11, expected_updates=10, stimulus=stimulus, stimulus_sha256=stimulus_sha
        )
        files[5].update(
            mode="negative-control",
            fault={
                "token": token,
                "purpose": "qualification_deliberate_assertion_failure",
                "stimulus_sha256": stimulus_sha,
                "expected_updates": 10,
                "actual_updates": 11,
            },
        )
        rows = files[3]
        rows[3]["status"] = "failed"
        outcome = files[4]
        outcome["checker_items"] = rows
        files = rewrite(root, files, rows=rows, outcome=outcome, manifest=files[5])
        result = invoke(
            root,
            files,
            "--expect",
            "negative-control",
            "--token",
            token,
            "--expected-fault-sha256",
            stimulus_sha,
        )
        assert result.returncode == 1, result.stdout
        wrong_digest = invoke(
            root,
            files,
            "--expect",
            "negative-control",
            "--token",
            token,
            "--expected-fault-sha256",
            "e" * 64,
        )
        assert wrong_digest.returncode == 2
        assert (
            json.loads(wrong_digest.stdout)["reason"] == "external_fault_digest_missing_or_mismatch"
        )
        assert (
            json.loads(wrong_digest.stdout)["qualification_error"]
            == "external_fault_digest_missing_or_mismatch"
        )


def test_h2_complete_to_rerun_gap_is_not_ignored_as_stage_dwell():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = observation["host_events"]
        events[0]["monotonic_ms"] = 0
        events[1]["monotonic_ms"] = 100_000
        events[2]["monotonic_ms"] = 100_100
        events[3]["monotonic_ms"] = 900_000
        events[4]["monotonic_ms"] = 2_000_000
        events[5]["monotonic_ms"] = 2_000_030
        observation["transition_window_ms"] = 1_100_000
        observation["transition_overlap_ms"] = 100
        observation["clock_samples"] = [
            {"host_ms": e["monotonic_ms"] + 2, "device_ms": e["monotonic_ms"]} for e in events
        ]
        observation["clock_uncertainty_ms"] = 0
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 1_100_000, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_complete_h1_control_count_mismatch_is_failed_not_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"]["E1A_CTL_H1_UNRELATED_UPDATE"]["updates"] = 9
        files[3][3]["status"] = "failed"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 1, result.stdout


def test_h3_positive_ledger_must_match_adverse_callback_measurement():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"][POSITIVE[2]].update(filter_result="ignored")
        files[3][2]["status"] = "passed"
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_control_outcomes_are_recomputed_from_observations():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"]["E1A_CTL_H3_BANDWIDTH_ONLY"]
        observation.update(
            filter_result="accepted", downstream_emission="emitted", visible_state="updated"
        )
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"]["E1A_CTL_H3_BANDWIDTH_ONLY"]
        observation.update(
            filter_result="accepted", downstream_emission="emitted", visible_state="updated"
        )
        files[3][5]["status"] = "failed"
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 1


def test_receipt_pins_and_contract():
    receipt_path = ROOT / "qualification/candidates/sa004_e1a_ads_slot_lifetime.v16.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    source = receipt["source_candidate"]
    for field in ("testcase_source", "checker_adapter"):
        pinned = ROOT / source[field]["path"]
        assert hashlib.sha256(pinned.read_bytes()).hexdigest() == source[field]["digest_sha256"]
    assert source["runner_source"]["commit_sha"] == "c84692c42b3fe87651a46bdffcaea157b826fc21"
    assert source["app_input_source"]["commit_sha"] == "81435a4cd07b250bb87145b87ea44f3cf41f91e0"
    assert (
        source["plan_source"]["sha256"]
        == "d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855"
    )
    assert len(receipt["assertion_ledger"]["assertions"]) == 7
    assert sum(row["kind"] == "control" for row in receipt["assertion_ledger"]["assertions"]) == 4


def test_h2_unrelated_host_pair_cannot_mask_required_handover():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, view, action, at_ms in (
            ("ready", "host-a", "view-a", "attach", 0),
            ("running", "host-a", "view-a", "detach", 100),
            ("running", "host-a", "view-a", "release", 101),
            ("complete", "host-c", "view-c", "attach", 300),
            ("complete", "host-c", "view-c", "release", 301),
            ("complete", "host-b", "view-b", "attach", 500),
            ("complete", "host-b", "view-b", "release", 600),
            ("rerun", "host-b", "view-b", "attach", 620),
            ("rerun", "host-b", "view-b", "release", 650),
        ):
            event = base.copy()
            event.update(stage=stage, host_id=host, view_id=view, event=action, monotonic_ms=at_ms)
            events.append(event)
        observation["host_events"] = events
        observation["clock_samples"] = [
            {"host_ms": 0, "device_ms": 0},
            {"host_ms": 650, "device_ms": 650},
        ]
        observation["clock_uncertainty_ms"] = 0
        observation["transition_window_ms"] = 0
        observation["transition_overlap_ms"] = 0
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 2
        assert json.loads(result.stdout)["reason"] == "h2_transition_hosts_incomplete"


def test_h2_overrun_preserves_measured_gap_and_uncertainty():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-a", "detach", 100),
            ("running", "host-a", "release", 400),
            ("running", "host-b", "attach", 500),
            ("complete", "host-b", "release", 600),
            ("rerun", "host-b", "attach", 620),
            ("rerun", "host-b", "release", 650),
        ):
            event = base.copy()
            event.update(
                stage=stage,
                host_id=host,
                view_id=f"view-{host}",
                event=action,
                monotonic_ms=at_ms,
            )
            events.append(event)
        observation["host_events"] = events
        observation["clock_samples"] = [
            {"host_ms": 0, "device_ms": 0},
            {"host_ms": 650, "device_ms": 650},
        ]
        observation["clock_uncertainty_ms"] = 0
        observation["transition_window_ms"] = 400
        observation["transition_overlap_ms"] = 0
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, result.stdout
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 400, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_h2_detach_identity_mismatch_is_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        events = files[5]["observations"][POSITIVE[1]]["host_events"]
        events[2]["view_id"] = "foreign-view"
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_h3_unknown_vocabulary_and_zero_lifecycle_are_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"][POSITIVE[2]]["filter_result"] = "maybe"
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        for checkpoint in files[5]["observations"][POSITIVE[0]]["checkpoints"]:
            checkpoint["lifecycle_counts"] = dict.fromkeys(
                ("bind", "create", "attach", "detach", "release"), 0
            )
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_h2_duplicate_release_is_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        release = next(
            event.copy() for event in observation["host_events"] if event["event"] == "release"
        )
        release["monotonic_ms"] += 1
        observation["host_events"].append(release)
        observation["host_events"].sort(key=lambda event: event["monotonic_ms"])
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 2, result.stdout
        assert json.loads(result.stdout)["reason"] == "h2_release_identity_mismatch"


def test_h2_old_detached_identity_cannot_release_after_new_lifecycle():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        events = files[5]["observations"][POSITIVE[1]]["host_events"]
        prior_release = events[2].copy()
        prior_release.update(stage="complete", event="release", monotonic_ms=150)
        old = events[2].copy()
        old.update(stage="complete", view_id="view-a2", event="attach", monotonic_ms=201)
        new_close = events[2].copy()
        new_close.update(stage="rerun", view_id="view-a2", event="detach", monotonic_ms=202)
        old_release = events[2].copy()
        old_release.update(stage="rerun", event="release", monotonic_ms=203)
        events[3:3] = [prior_release, old, new_close, old_release]
        events.sort(key=lambda event: event["monotonic_ms"])
        files[5]["observations"][POSITIVE[1]]["transition_window_ms"] = 18
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 2, result.stdout
        assert json.loads(result.stdout)["reason"] == "h2_release_identity_mismatch"


def test_h2_requires_running_to_complete_handover():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        # Keep a Ready overlap but move the second host's lifetime before Running.
        observation["host_events"][1]["stage"] = "ready"
        observation["host_events"][2]["stage"] = "ready"
        observation["host_events"][3]["stage"] = "ready"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 2, result.stdout
        assert json.loads(result.stdout)["reason"] == "h2_stage_coverage_incomplete"


def test_h1_all_zero_lifecycle_checkpoint_is_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        cp = files[5]["observations"][POSITIVE[0]]["checkpoints"][0]
        cp["lifecycle_counts"] = {
            key: 0 for key in ("bind", "create", "attach", "detach", "release")
        }
        files = rewrite(root, files)
        assert invoke(root, files).returncode == 2


def test_h2_endpoint_clock_samples_cover_realistic_stage_dwell():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        for event, at_ms in zip(
            observation["host_events"], (0, 10_000, 10_100, 30_000, 60_000, 60_030)
        ):
            event["monotonic_ms"] = at_ms
        observation["clock_samples"] = [
            {"host_ms": 0, "device_ms": 0},
            {"host_ms": 60_030, "device_ms": 60_030},
        ]
        observation["clock_uncertainty_ms"] = 0
        observation["transition_window_ms"] = 0
        observation["transition_overlap_ms"] = 100
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 30_000, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_boolean_and_float_h2_overlap_are_rejected_by_type():
    for value in (True, 50.0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = fixture(root)
            files[5]["observations"][POSITIVE[1]]["transition_overlap_ms"] = value
            files = rewrite(root, files)
            result = invoke(root, files)
            assert result.returncode == 2, result.stdout
            assert json.loads(result.stdout)["reason"] == "h2_transition_overlap_type_invalid"


def test_journey_inspects_cli_source_without_help_invocation():
    journey = (ROOT / "qualification/journeys/sa004_e1a_ads_slot_lifetime.v16.md").read_text()
    assert "inspect the pinned runner CLI source statically with Git" in journey
    assert "uv run artemis run --help" not in journey
    assert "--standalone" in journey


def test_h2_contiguous_pair_overlap_survives_unrelated_boundaries():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-b", "attach", 100),
            ("running", "host-a", "detach", 400),
            ("running", "host-a", "release", 400),
            ("running", "host-a", "attach", 400),
            ("complete", "host-a", "detach", 700),
            ("complete", "host-a", "release", 701),
            ("complete", "host-b", "release", 702),
            ("rerun", "host-b", "attach", 720),
            ("rerun", "host-b", "release", 750),
        ):
            event = base.copy()
            event.update(
                stage=stage,
                host_id=host,
                view_id=f"view-{host}",
                event=action,
                monotonic_ms=at_ms,
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[
                {"host_ms": 0, "device_ms": 0},
                {"host_ms": 750, "device_ms": 750},
            ],
            clock_uncertainty_ms=0,
            transition_hosts=["host-a", "host-b"],
            transition_window_ms=18,
            transition_overlap_ms=300,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_overlap_overrun", diagnostic
        assert diagnostic["measured_ms"] == 600


def test_h2_undeclared_in_range_host_is_inconclusive():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        for action, at_ms in (("attach", 75), ("release", 80)):
            event = base.copy()
            event.update(
                stage="running",
                host_id="host-c",
                view_id="view-c",
                event=action,
                monotonic_ms=at_ms,
            )
            observation["host_events"].append(event)
        observation["host_events"].sort(key=lambda event: event["monotonic_ms"])
        observation["transition_hosts"] = ["host-a", "host-b"]
        observation["transition_overlap_ms"] = 25
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_hosts_incomplete", diagnostic


def test_h1_direct_release_does_not_require_detach():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        checkpoints = files[5]["observations"][POSITIVE[0]]["checkpoints"]
        for checkpoint in checkpoints:
            checkpoint["lifecycle_counts"]["detach"] = 0
            checkpoint["lifecycle_counts"]["release"] = 1
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement"


def test_ready_to_rerun_host_spanning_handover_is_not_hidden_by_stage_tags():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-b", "attach", 100),
            ("complete", "host-b", "detach", 2000),
            ("complete", "host-b", "release", 2001),
            ("rerun", "host-a", "detach", 5000),
            ("rerun", "host-a", "release", 5001),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 5001, "device_ms": 5001}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-b"],
            transition_window_ms=0,
            transition_overlap_ms=0,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_hosts_incomplete", diagnostic
        assert diagnostic["observed_hosts"] == ["host-a", "host-b"]
        observation["transition_hosts"] = ["host-a", "host-b"]
        observation["transition_overlap_ms"] = 1900
        files[5]["hypothesis_results"][POSITIVE[1]] = "supported"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_overlap_overrun", diagnostic
        assert diagnostic["measured_ms"] == 1900


def test_gap_uses_adjacent_occupied_intervals_not_unrelated_closes():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-b", "attach", 50),
            ("running", "host-b", "detach", 75),
            ("running", "host-b", "release", 76),
            ("running", "host-a", "detach", 100),
            ("running", "host-a", "release", 101),
            ("running", "host-b", "attach", 150),
            ("complete", "host-b", "detach", 200),
            ("complete", "host-b", "release", 201),
            ("complete", "host-c", "attach", 250),
            ("complete", "host-c", "detach", 300),
            ("complete", "host-c", "release", 301),
            ("rerun", "host-c", "attach", 302),
            ("rerun", "host-c", "release", 303),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 303, "device_ms": 303}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-a", "host-b", "host-c"],
            transition_window_ms=50,
            transition_overlap_ms=25,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement", diagnostic


def test_complete_ctl_h2_expectation_contradiction_is_exit_one():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["expected_parent_change"] = True
        files[3][4]["status"] = "failed"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 1, diagnostic
        assert diagnostic["reason"] == "complete_observation_assertion_failed", diagnostic
        assert diagnostic["failed_assertions"] == ["E1A_CTL_H2_PARENT_TRANSITION"]


def test_h2_ready_to_running_boundary_gap_is_measured():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("ready", "host-a", "detach", 10),
            ("ready", "host-a", "release", 11),
            ("running", "host-b", "attach", 5000),
            ("complete", "host-b", "detach", 5100),
            ("complete", "host-b", "release", 5101),
            ("rerun", "host-b", "attach", 5200),
            ("rerun", "host-b", "release", 5300),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 5300, "device_ms": 5300}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-a", "host-b"],
            transition_window_ms=0,
            transition_overlap_ms=0,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 4990, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_h2_complete_to_rerun_boundary_gap_is_measured():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-a", "detach", 50),
            ("running", "host-a", "release", 51),
            ("complete", "host-b", "attach", 60),
            ("complete", "host-b", "detach", 100),
            ("complete", "host-b", "release", 101),
            ("rerun", "host-c", "attach", 5000),
            ("rerun", "host-c", "detach", 5100),
            ("rerun", "host-c", "release", 5101),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 5101, "device_ms": 5101}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-a", "host-b", "host-c"],
            transition_window_ms=10,
            transition_overlap_ms=0,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 4900, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_h2_excludes_unrelated_ready_stage_gap():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("ready", "host-a", "detach", 100),
            ("ready", "host-a", "release", 101),
            ("ready", "host-x", "attach", 900),
            ("ready", "host-x", "detach", 1000),
            ("ready", "host-x", "release", 1001),
            ("running", "host-b", "attach", 1100),
            ("complete", "host-b", "detach", 1200),
            ("complete", "host-b", "release", 1201),
            ("rerun", "host-b", "attach", 1300),
            ("rerun", "host-b", "detach", 1400),
            ("rerun", "host-b", "release", 1401),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 1401, "device_ms": 1401}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-b", "host-x"],
            transition_window_ms=100,
            transition_overlap_ms=0,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement", diagnostic


def test_h2_largest_adjacent_union_gap_is_retained_not_minimum():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        events = []
        for stage, host, action, at_ms in (
            ("ready", "host-a", "attach", 0),
            ("running", "host-a", "detach", 1000),
            ("running", "host-b", "attach", 1050),
            ("running", "host-b", "detach", 1100),
            ("running", "host-c", "attach", 1500),
            ("complete", "host-c", "detach", 1600),
            ("complete", "host-c", "release", 1601),
            ("rerun", "host-c", "attach", 1620),
            ("rerun", "host-c", "release", 1650),
        ):
            event = base.copy()
            event.update(
                stage=stage, host_id=host, view_id=f"view-{host}", event=action, monotonic_ms=at_ms
            )
            events.append(event)
        observation.update(
            host_events=events,
            clock_samples=[{"host_ms": 0, "device_ms": 0}, {"host_ms": 1650, "device_ms": 1650}],
            clock_uncertainty_ms=0,
            transition_hosts=["host-a", "host-b", "host-c"],
            transition_window_ms=400,
            transition_overlap_ms=0,
        )
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 400, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def _events_for_h2(observation, rows):
    base = observation["host_events"][0]
    events = []
    for stage, host, action, at_ms in rows:
        event = base.copy()
        event.update(
            stage=stage,
            host_id=host,
            view_id=f"view-{host}",
            event=action,
            monotonic_ms=at_ms,
        )
        events.append(event)
    return events


def _set_h2_events(files, events, declared_hosts, window_ms=0, overlap_ms=0):
    observation = files[5]["observations"][POSITIVE[1]]
    observation.update(
        host_events=events,
        clock_samples=[
            {"host_ms": 0, "device_ms": 0},
            {"host_ms": events[-1]["monotonic_ms"], "device_ms": events[-1]["monotonic_ms"]},
        ],
        clock_uncertainty_ms=0,
        transition_hosts=declared_hosts,
        transition_window_ms=window_ms,
        transition_overlap_ms=overlap_ms,
    )
    files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
    files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"


def test_h2_gap_crossing_skipped_ready_running_complete_tags_is_measured():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "host-a", "attach", 0),
                ("ready", "host-a", "detach", 40),
                ("running", "host-a", "release", 41),
                ("complete", "host-b", "attach", 4940),
                ("complete", "host-b", "detach", 4950),
                ("complete", "host-b", "release", 4950),
                ("rerun", "host-b", "attach", 4950),
                ("rerun", "host-b", "release", 4960),
            ],
        )
        _set_h2_events(files, events, ["host-b"])
        files = rewrite(root, files)
        hidden = invoke(root, files)
        hidden_diagnostic = json.loads(hidden.stdout)
        assert hidden.returncode == 2, hidden_diagnostic
        assert hidden_diagnostic["reason"] == "h2_transition_hosts_incomplete", hidden_diagnostic
        _set_h2_events(files, events, ["host-a", "host-b"])
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 4900, diagnostic
        assert diagnostic["maximum_ms"] == 350
        assert diagnostic["clock_uncertainty_ms"] == 0


def test_h2_gap_crossing_running_to_rerun_tags_is_measured():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "host-a", "attach", 0),
                ("running", "host-a", "detach", 40),
                ("complete", "host-a", "release", 41),
                ("rerun", "host-b", "attach", 4940),
                ("rerun", "host-b", "detach", 4950),
                ("rerun", "host-b", "release", 4951),
            ],
        )
        _set_h2_events(files, events, ["host-a"])
        files = rewrite(root, files)
        hidden = invoke(root, files)
        hidden_diagnostic = json.loads(hidden.stdout)
        assert hidden.returncode == 2, hidden_diagnostic
        assert hidden_diagnostic["reason"] == "h2_transition_hosts_incomplete", hidden_diagnostic
        _set_h2_events(files, events, ["host-a", "host-b"])
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 4900, diagnostic
        assert diagnostic["maximum_ms"] == 350


def test_h2_ready_to_running_overlap_is_measured_across_boundary():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "host-a", "attach", 0),
                ("ready", "host-b", "attach", 100),
                ("running", "host-b", "detach", 900),
                ("complete", "host-b", "release", 901),
                ("complete", "host-a", "detach", 1000),
                ("complete", "host-a", "release", 1001),
                ("rerun", "host-a", "attach", 1010),
                ("rerun", "host-a", "release", 1020),
            ],
        )
        _set_h2_events(files, events, ["host-a", "host-b"], window_ms=10)
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_overlap_overrun", diagnostic
        assert diagnostic["measured_ms"] == 800, diagnostic
        assert diagnostic["maximum_ms"] == 350


def test_h2_nested_lifetimes_keep_the_largest_union_end_and_gap():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "outer", "attach", 0),
                ("running", "inner", "attach", 100),
                ("running", "inner", "detach", 150),
                ("running", "inner", "release", 151),
                ("complete", "outer", "detach", 300),
                ("complete", "outer", "release", 301),
                ("complete", "next", "attach", 350),
                ("complete", "next", "detach", 400),
                ("complete", "next", "release", 401),
                ("rerun", "next", "attach", 410),
                ("rerun", "next", "release", 420),
            ],
        )
        _set_h2_events(files, events, ["inner", "next", "outer"], window_ms=50, overlap_ms=50)
        files[5]["hypothesis_results"][POSITIVE[1]] = "supported"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement", diagnostic


def test_h2_nested_boundary_union_retains_each_observed_host():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "outer", "attach", 0),
                ("ready", "nested", "attach", 10),
                ("ready", "nested", "detach", 20),
                ("ready", "nested", "release", 21),
                ("ready", "outer", "detach", 40),
                ("running", "outer", "release", 41),
                ("complete", "next", "attach", 4940),
                ("complete", "next", "detach", 4950),
                ("complete", "next", "release", 4950),
                ("rerun", "next", "attach", 4950),
                ("rerun", "next", "release", 4960),
            ],
        )
        _set_h2_events(files, events, ["nested", "next", "outer"], window_ms=0, overlap_ms=0)
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 2, diagnostic
        assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
        assert diagnostic["measured_ms"] == 4900, diagnostic
        assert diagnostic["maximum_ms"] == 350


def test_h2_nested_outer_lifetime_bridges_inner_union_gap():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "prior", "attach", 0),
                ("ready", "outer", "attach", 50),
                ("running", "prior", "detach", 90),
                ("running", "prior", "release", 91),
                ("running", "inner", "attach", 100),
                ("running", "inner", "detach", 150),
                ("running", "inner", "release", 151),
                ("complete", "outer", "detach", 300),
                ("complete", "outer", "release", 300),
                ("rerun", "outer", "attach", 300),
                ("rerun", "outer", "release", 301),
            ],
        )
        _set_h2_events(files, events, ["inner", "outer", "prior"], window_ms=0, overlap_ms=50)
        files[5]["hypothesis_results"][POSITIVE[1]] = "supported"
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement", diagnostic


def test_h2_nested_ready_host_union_survives_end_first_sorting():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        events = _events_for_h2(
            observation,
            [
                ("ready", "A", "attach", 0),
                ("ready", "B", "attach", 100),
                ("ready", "B", "detach", 150),
                ("ready", "B", "release", 151),
                ("ready", "C", "attach", 200),
                ("ready", "C", "detach", 250),
                ("ready", "C", "release", 251),
                ("ready", "A", "detach", 300),
                ("ready", "A", "release", 301),
                ("running", "D", "attach", 400),
                ("complete", "D", "detach", 450),
                ("complete", "D", "release", 451),
                ("rerun", "E", "attach", 500),
                ("rerun", "E", "detach", 520),
                ("rerun", "E", "release", 521),
            ],
        )
        _set_h2_events(files, events, ["A", "B", "C", "D", "E"], window_ms=100)
        files = rewrite(root, files)
        result = invoke(root, files)
        diagnostic = json.loads(result.stdout)
        assert result.returncode == 0, diagnostic
        assert diagnostic["reason"] == "complete_measurement", diagnostic


def boundary_overlap_case(root, overlap_ms, crossing_first):
    files = fixture(root)
    observation = files[5]["observations"][POSITIVE[1]]
    base = observation["host_events"][0]
    if crossing_first:
        cross, short = "host-a", "host-z"
        rows = (
            ("ready", cross, "attach", 0),
            ("ready", short, "attach", 100),
            ("ready", short, "detach", 100 + overlap_ms),
            ("ready", short, "release", 100 + overlap_ms),
            ("running", cross, "detach", 101 + overlap_ms),
            ("running", cross, "release", 101 + overlap_ms),
            ("running", cross, "attach", 102 + overlap_ms),
            ("complete", cross, "detach", 103 + overlap_ms),
            ("complete", cross, "release", 103 + overlap_ms),
            ("rerun", cross, "attach", 104 + overlap_ms),
            ("rerun", cross, "release", 105 + overlap_ms),
        )
        final_ms = 105 + overlap_ms
        window_ms = 1
    else:
        cross, short = "host-z", "host-a"
        rows = (
            ("ready", cross, "attach", 0),
            ("running", short, "attach", 50),
            ("running", cross, "detach", 50 + overlap_ms),
            ("running", cross, "release", 50 + overlap_ms),
            ("running", short, "detach", 51 + overlap_ms),
            ("running", short, "release", 51 + overlap_ms),
            ("running", cross, "attach", 52 + overlap_ms),
            ("complete", cross, "detach", 53 + overlap_ms),
            ("complete", cross, "release", 53 + overlap_ms),
            ("rerun", cross, "attach", 54 + overlap_ms),
            ("rerun", cross, "release", 55 + overlap_ms),
        )
        final_ms = 55 + overlap_ms
        window_ms = 1
    events = []
    for stage, host, action, at_ms in rows:
        event = base.copy()
        event.update(
            host_id=host,
            view_id=f"view-{host}",
            stage=stage,
            event=action,
            monotonic_ms=at_ms,
        )
        events.append(event)
    observation["host_events"] = events
    observation["transition_hosts"] = sorted((cross, short))
    observation["transition_window_ms"] = window_ms
    observation["transition_overlap_ms"] = overlap_ms
    observation["clock_samples"] = [
        {"host_ms": 0, "device_ms": 0},
        {"host_ms": final_ms, "device_ms": final_ms},
    ]
    observation["clock_uncertainty_ms"] = 0
    files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
    return rewrite(root, files)


def test_one_crossing_host_overlap_is_counted_in_both_host_orders():
    for overlap_ms in (400, 1900):
        for crossing_first in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                files = boundary_overlap_case(root, overlap_ms, crossing_first)
                result = invoke(root, files)
                diagnostic = json.loads(result.stdout)
                assert result.returncode == 2, diagnostic
                assert diagnostic["reason"] == "h2_transition_overlap_overrun", diagnostic
                assert diagnostic["measured_ms"] == overlap_ms, diagnostic
                assert diagnostic["maximum_ms"] == 350, diagnostic
                assert diagnostic["clock_uncertainty_ms"] == 0, diagnostic


def test_uncertainty_adjusted_gap_equality_passes_and_overrun_retains_measurement():
    for gap_ms in (340, 341):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = fixture(root)
            observation = files[5]["observations"][POSITIVE[1]]
            events = observation["host_events"]
            events[4]["monotonic_ms"] = 200
            events[4]["stage"] = "complete"
            events[5]["monotonic_ms"] = 201
            events[5]["stage"] = "complete"
            events[4]["host_id"] = "host-b"
            events[5]["host_id"] = "host-b"
            events[4]["view_id"] = "view-b"
            events[5]["view_id"] = "view-b"
            events[4]["event"] = "attach"
            events[5]["event"] = "release"
            events[4]["monotonic_ms"] = 200 + gap_ms
            events[5]["monotonic_ms"] = 201 + gap_ms
            # Move the rerun lifetime after the measurement gap.
            events[4]["stage"] = "rerun"
            events[5]["stage"] = "rerun"
            observation["transition_hosts"] = ["host-a", "host-b"]
            observation["transition_window_ms"] = gap_ms
            observation["transition_overlap_ms"] = 50
            end_ms = 201 + gap_ms
            observation["clock_samples"] = [
                {"host_ms": 0, "device_ms": 0},
                {"host_ms": end_ms + 10, "device_ms": end_ms},
            ]
            observation["clock_uncertainty_ms"] = 10
            files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
            files = rewrite(root, files)
            result = invoke(root, files)
            if gap_ms == 340:
                assert result.returncode == 0, result.stdout
                assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[1]] == "supported"
            else:
                diagnostic = json.loads(result.stdout)
                assert result.returncode == 2, diagnostic
                assert diagnostic["reason"] == "h2_transition_window_overrun", diagnostic
                assert diagnostic["measured_ms"] == 341, diagnostic
                assert diagnostic["maximum_ms"] == 340, diagnostic
                assert diagnostic["clock_uncertainty_ms"] == 10, diagnostic


def test_uncertainty_adjusted_overlap_equality_passes_and_overrun_is_explained():
    for overlap_ms in (340, 341):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = boundary_overlap_case(root, overlap_ms, crossing_first=True)
            observation = files[5]["observations"][POSITIVE[1]]
            observation["clock_samples"] = [
                {"host_ms": 0, "device_ms": 0},
                {"host_ms": 2130, "device_ms": 2120},
            ]
            observation["clock_uncertainty_ms"] = 10
            files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = observation[
                "host_events"
            ]
            files = rewrite(root, files)
            result = invoke(root, files)
            if overlap_ms == 340:
                assert result.returncode == 0, result.stdout
            else:
                diagnostic = json.loads(result.stdout)
                assert result.returncode == 2, diagnostic
                assert diagnostic["reason"] == "h2_transition_overlap_overrun", diagnostic
                assert diagnostic["measured_ms"] == 341, diagnostic
                assert diagnostic["maximum_ms"] == 340, diagnostic
                assert diagnostic["clock_uncertainty_ms"] == 10, diagnostic


def test_h2_unrelated_ready_stage_overlap_is_excluded_from_timing():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = fixture(root)
        observation = files[5]["observations"][POSITIVE[1]]
        base = observation["host_events"][0]
        rows = (
            ("ready", "host-a", "attach", 0),
            ("ready", "host-c", "attach", 0),
            ("ready", "host-a", "detach", 20),
            ("ready", "host-a", "release", 20),
            ("ready", "host-c", "detach", 20),
            ("ready", "host-c", "release", 20),
            ("running", "host-b", "attach", 50),
            ("complete", "host-b", "release", 200),
            ("rerun", "host-b", "attach", 220),
            ("rerun", "host-b", "release", 250),
        )
        events = []
        for stage, host, action, at_ms in rows:
            event = base.copy()
            event.update(
                host_id=host,
                view_id=f"view-{host}",
                stage=stage,
                event=action,
                monotonic_ms=at_ms,
            )
            events.append(event)
        observation["host_events"] = events
        observation["transition_hosts"] = ["host-a", "host-b", "host-c"]
        observation["transition_window_ms"] = 30
        observation["transition_overlap_ms"] = 0
        observation["clock_samples"] = [
            {"host_ms": 0, "device_ms": 0},
            {"host_ms": 250, "device_ms": 250},
        ]
        observation["clock_uncertainty_ms"] = 0
        files[5]["observations"]["E1A_CTL_H2_PARENT_TRANSITION"]["host_events"] = events
        files[5]["hypothesis_results"][POSITIVE[1]] = "rejected"
        files = rewrite(root, files)
        result = invoke(root, files)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[1]] == "rejected"


if __name__ == "__main__":
    for check in (
        test_complete_assertion_failure_is_native_failed,
        test_flat_listener_hypothesis_is_valid_diagnostic_pass,
        test_independent_identity_and_artifact_integrity_fail_closed,
        test_stable_h2_ownership_is_a_valid_rejected_hypothesis,
        test_h3_rejected_hypothesis_is_still_a_complete_measurement,
        test_h2_parent_ownership_transition_is_a_supported_measurement,
        test_h1_control_identity_change_fails_and_lifecycle_regression_is_inconclusive,
        test_native_prior_attempts_count_and_verify_rows_are_rejected,
        test_malformed_direct_inputs_return_inconclusive,
        test_unknown_manifest_fields_and_missing_measurements_fail_closed,
        test_qualification_fields_are_rejected_in_measurement_mode,
        test_native_incomplete_unknown_unchecked_and_counter_mismatch_fail_closed,
        test_negative_control_requires_purpose_bound_control_token,
        test_control_outcomes_are_recomputed_from_observations,
        test_h2_complete_to_rerun_gap_is_not_ignored_as_stage_dwell,
        test_complete_h1_control_count_mismatch_is_failed_not_inconclusive,
        test_h3_positive_ledger_must_match_adverse_callback_measurement,
        test_bad_negative_control_fault_does_not_qualify,
        test_h2_unrelated_host_pair_cannot_mask_required_handover,
        test_h2_overrun_preserves_measured_gap_and_uncertainty,
        test_h2_detach_identity_mismatch_is_inconclusive,
        test_h3_unknown_vocabulary_and_zero_lifecycle_are_inconclusive,
        test_receipt_pins_and_contract,
        test_h2_duplicate_release_is_inconclusive,
        test_h2_old_detached_identity_cannot_release_after_new_lifecycle,
        test_h2_requires_running_to_complete_handover,
        test_h1_all_zero_lifecycle_checkpoint_is_inconclusive,
        test_h2_endpoint_clock_samples_cover_realistic_stage_dwell,
        test_boolean_and_float_h2_overlap_are_rejected_by_type,
        test_journey_inspects_cli_source_without_help_invocation,
        test_h2_contiguous_pair_overlap_survives_unrelated_boundaries,
        test_h2_undeclared_in_range_host_is_inconclusive,
        test_h1_direct_release_does_not_require_detach,
        test_ready_to_rerun_host_spanning_handover_is_not_hidden_by_stage_tags,
        test_gap_uses_adjacent_occupied_intervals_not_unrelated_closes,
        test_complete_ctl_h2_expectation_contradiction_is_exit_one,
        test_h2_ready_to_running_boundary_gap_is_measured,
        test_h2_complete_to_rerun_boundary_gap_is_measured,
        test_h2_excludes_unrelated_ready_stage_gap,
        test_h2_largest_adjacent_union_gap_is_retained_not_minimum,
        test_h2_gap_crossing_skipped_ready_running_complete_tags_is_measured,
        test_h2_gap_crossing_running_to_rerun_tags_is_measured,
        test_h2_ready_to_running_overlap_is_measured_across_boundary,
        test_h2_nested_lifetimes_keep_the_largest_union_end_and_gap,
        test_h2_nested_boundary_union_retains_each_observed_host,
        test_h2_nested_outer_lifetime_bridges_inner_union_gap,
        test_h2_nested_ready_host_union_survives_end_first_sorting,
        test_one_crossing_host_overlap_is_counted_in_both_host_orders,
        test_uncertainty_adjusted_gap_equality_passes_and_overrun_retains_measurement,
        test_uncertainty_adjusted_overlap_equality_passes_and_overrun_is_explained,
        test_h2_unrelated_ready_stage_overlap_is_excluded_from_timing,
    ):
        check()
    print("E1a v16 adapter regression checks passed")
