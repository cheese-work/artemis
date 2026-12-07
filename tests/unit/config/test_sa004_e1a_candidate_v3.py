"""Regression checks for the E1a v3 fail-closed adapter."""

import json
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "qualification/tools/e1a_ledger_exit_v3.py"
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


def evidence(status="passed", hypothesis="rejected"):
    records = [
        {
            "attempt_id": "final#10",
            "kind": "assert",
            "item_text": key,
            "status": status,
            "evidence": f"artifact:{key}",
        }
        for key in IDS
    ]
    outcome = {
        "task_status": "completed",
        "session_id": "s1",
        "run_id": "r1",
        "candidate_sha256": "c" * 64,
        "apk_sha256": "a" * 64,
        "tests": {
            "passed": 7 if status == "passed" else 0,
            "failed": 7 if status == "failed" else 0,
            "inconclusive": 0,
            "unchecked": 0,
            "retired": 0,
            "retired_items": [],
        },
    }
    manifest = {
        "schema": "e1a-observation-v3",
        "complete": True,
        "session_id": "s1",
        "run_id": "r1",
        "candidate_sha256": "c" * 64,
        "apk_sha256": "a" * 64,
        "required_assertions": list(IDS),
        "observations": {key: {"status": "observed", "artifact": f"{key}.json"} for key in IDS},
        "hypothesis_results": {key: hypothesis for key in POSITIVE},
    }
    return records, outcome, manifest


def invoke(tmp, records=None, outcome=None, manifest=None, args=()):
    default_records, default_outcome, default_manifest = evidence()
    files = (
        records if records is not None else default_records,
        outcome if outcome is not None else default_outcome,
        manifest if manifest is not None else default_manifest,
    )
    paths = [Path(tmp) / name for name in ("ledger.jsonl", "outcome.json", "manifest.json")]
    paths[0].write_text("".join(json.dumps(row) + "\n" for row in files[0]), encoding="utf-8")
    paths[1].write_text(json.dumps(files[1]), encoding="utf-8")
    files[2]["ledger_sha256"] = hashlib.sha256(paths[0].read_bytes()).hexdigest()
    files[2]["run_outcome_sha256"] = hashlib.sha256(paths[1].read_bytes()).hexdigest()
    paths[2].write_text(json.dumps(files[2]), encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            "--ledger",
            str(paths[0]),
            "--run-outcome",
            str(paths[1]),
            "--observation-manifest",
            str(paths[2]),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_complete_rejected_hypothesis_is_valid_diagnostic():
    with tempfile.TemporaryDirectory() as tmp:
        result = invoke(tmp)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["hypothesis_results"][POSITIVE[0]] == "rejected"


def test_failed_native_run_and_inconsistent_counts_are_inconclusive():
    for mutate in (
        lambda o: o.update(task_status="failed"),
        lambda o: o["tests"].update(failed=3, passed=4),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            _, outcome, _ = evidence()
            mutate(outcome)
            assert invoke(tmp, outcome=outcome).returncode == 2


def test_bad_status_and_identity_mismatch_are_inconclusive():
    for status in ([], {}, "unchecked"):
        with tempfile.TemporaryDirectory() as tmp:
            records, _, _ = evidence()
            records[0]["status"] = status
            assert invoke(tmp, records=records).returncode == 2
    with tempfile.TemporaryDirectory() as tmp:
        _, _, manifest = evidence()
        manifest["run_id"] = "other"
        assert invoke(tmp, manifest=manifest).returncode == 2


def test_final_attempt_verification_failure_is_reconciled():
    with tempfile.TemporaryDirectory() as tmp:
        records, outcome, _ = evidence()
        records.extend(
            {
                "attempt_id": "final#10",
                "kind": "verify",
                "item_text": key,
                "status": "failed",
                "evidence": "verify says failure",
            }
            for key in [IDS[0]]
        )
        outcome["tests"].update(passed=6, failed=1)
        result = invoke(tmp, records=records, outcome=outcome)
        assert result.returncode == 1, result.stdout
        assert json.loads(result.stdout)["failed_assertions"] == [IDS[0]]


def test_negative_control_requires_exactly_one_named_failure():
    with tempfile.TemporaryDirectory() as tmp:
        records, outcome, _ = evidence()
        records[0]["status"] = "failed"
        outcome["tests"].update(passed=6, failed=1)
        result = invoke(
            tmp, records, outcome, args=("--expect", "negative-control", "--token", IDS[0])
        )
        assert result.returncode == 1, result.stdout
        records[1]["status"] = "failed"
        outcome["tests"].update(passed=5, failed=2)
        assert (
            invoke(
                tmp, records, outcome, args=("--expect", "negative-control", "--token", IDS[0])
            ).returncode
            == 2
        )


def test_missing_manifest_field_or_observation_is_inconclusive():
    with tempfile.TemporaryDirectory() as tmp:
        _, _, manifest = evidence()
        del manifest["observations"][IDS[0]]
        assert invoke(tmp, manifest=manifest).returncode == 2


def test_latest_final_attempt_wins_and_invalid_ledgers_fail_closed():
    with tempfile.TemporaryDirectory() as tmp:
        records, _, _ = evidence()
        records.extend(
            {
                "attempt_id": "final#2",
                "kind": "assert",
                "item_text": key,
                "status": "failed",
                "evidence": "older attempt",
            }
            for key in IDS
        )
        assert invoke(tmp, records=records).returncode == 0
    for mutate in (
        lambda rows: rows.pop(),
        lambda rows: rows.append(rows[0].copy()),
        lambda rows: rows[0].update(item_text="E1A_UNKNOWN"),
        lambda rows: rows[0].update(status="unchecked"),
        lambda rows: rows[0].update(status=[]),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            rows, _, _ = evidence()
            mutate(rows)
            assert invoke(tmp, records=rows).returncode == 2


def test_receipt_binds_exact_candidate_digests_and_contract():
    receipt_path = ROOT / "qualification/candidates/sa004_e1a_ads_slot_lifetime.v3.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    source = receipt["source_candidate"]
    assert receipt["candidate_version"] == 3
    assert source["runner_source"]["commit_sha"] == "c84692c42b3fe87651a46bdffcaea157b826fc21"
    assert source["app_input_source"]["commit_sha"] == "81435a4cd07b250bb87145b87ea44f3cf41f91e0"
    assert (
        source["plan_source"]["sha256"]
        == "d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855"
    )
    for item in (source["testcase_source"], source["checker_adapter"]):
        assert (
            hashlib.sha256((ROOT / item["path"]).read_bytes()).hexdigest() == item["digest_sha256"]
        )
    assertions = receipt["assertion_ledger"]["assertions"]
    assert sum(row["kind"] == "positive" for row in assertions) == 3
    assert sum(row["kind"] == "control" for row in assertions) == 4


if __name__ == "__main__":
    for test in (
        test_complete_rejected_hypothesis_is_valid_diagnostic,
        test_failed_native_run_and_inconsistent_counts_are_inconclusive,
        test_bad_status_and_identity_mismatch_are_inconclusive,
        test_final_attempt_verification_failure_is_reconciled,
        test_negative_control_requires_exactly_one_named_failure,
        test_missing_manifest_field_or_observation_is_inconclusive,
        test_latest_final_attempt_wins_and_invalid_ledgers_fail_closed,
        test_receipt_binds_exact_candidate_digests_and_contract,
    ):
        test()
    print("E1a v3 adapter regression checks passed")
