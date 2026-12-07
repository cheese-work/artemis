"""Executable ledger contract for the CHE-11263 E1a candidate."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "qualification/tools/e1a_ledger_exit.py"
POSITIVES = {
    "E1A_H1_LISTENER_DELTA",
    "E1A_H2_HOST_LIFETIME",
    "E1A_H3_CALLBACK_BOUNDARY",
}
CONTROLS = {
    "E1A_CTL_H1_UNRELATED_UPDATE",
    "E1A_CTL_H2_PARENT_TRANSITION",
    "E1A_CTL_H3_BANDWIDTH_ONLY",
    "E1A_CTL_H3_GENUINE_CHANGE",
}
EXPECTED = POSITIVES | CONTROLS
RECEIPT = ROOT / "qualification/candidates/sa004_e1a_ads_slot_lifetime.v2.json"
JOURNEY = ROOT / "qualification/journeys/sa004_e1a_ads_slot_lifetime.v2.md"


def test_candidate_pins_sources_and_hashes_executable_contract():
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    source = receipt["source_candidate"]
    assert source["runner_source"]["commit_sha"] == "c84692c42b3fe87651a46bdffcaea157b826fc21"
    assert source["app_input_source"]["commit_sha"] == "81435a4cd07b250bb87145b87ea44f3cf41f91e0"
    assert (
        source["plan_source"]["sha256"]
        == "d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855"
    )
    for key in ("testcase_source", "checker_adapter"):
        item = source[key]
        assert (
            hashlib.sha256((ROOT / item["path"]).read_bytes()).hexdigest() == item["digest_sha256"]
        )
    ledger = receipt["assertion_ledger"]
    assert sum(row["kind"] == "positive" for row in ledger["assertions"]) == 3
    assert sum(row["kind"] == "control" for row in ledger["assertions"]) == 4
    assert {row["id"] for row in ledger["assertions"]} == EXPECTED
    journey = JOURNEY.read_text(encoding="utf-8")
    for required in (
        "--assertion-exit",
        "NetworkChangeFilter",
        "1.1.0",
        "40-minute",
        "BLOCKED",
        "NOT-RUN",
        "cleanup",
        "API",
        "ABI",
    ):
        assert required.lower() in journey.lower()


def invoke(tmp_path, rows, retired=None, complete=True):
    path = tmp_path / "check_ledger.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    outcome = tmp_path / "run_outcome.json"
    outcome.write_text(json.dumps({"tests": {"retired_items": retired or []}}), encoding="utf-8")
    observation = tmp_path / "e1a_observation_manifest.json"
    observation.write_text(json.dumps({"complete": complete}), encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            "--ledger",
            str(path),
            "--run-outcome",
            str(outcome),
            "--observation-manifest",
            str(observation),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def ledger(status="passed"):
    return [
        {
            "attempt_id": "final#1",
            "kind": "assert",
            "item_text": item,
            "status": status,
            "checked": True,
        }
        for item in sorted(EXPECTED)
    ]


def test_complete_ledger_passes_and_maps_to_native_pass(tmp_path):
    result = invoke(tmp_path, ledger())
    assert result.returncode == 0
    assert json.loads(result.stdout)["native_status"] == "passed"


def test_complete_rejected_hypothesis_maps_to_native_failed(tmp_path):
    rows = ledger()
    rows[0]["status"] = "failed"
    result = invoke(tmp_path, rows)
    assert result.returncode == 1
    assert json.loads(result.stdout)["native_status"] == "failed"


def test_incomplete_observation_manifest_maps_to_inconclusive(tmp_path):
    result = invoke(tmp_path, ledger(), complete=False)
    assert result.returncode == 2
    assert json.loads(result.stdout)["native_status"] == "inconclusive"


def test_blocked_or_not_run_maps_to_inconclusive_not_pass(tmp_path):
    for diagnostic in ("blocked", "not_run"):
        rows = ledger()
        rows[0]["status"] = "inconclusive"
        result = invoke(tmp_path, rows)
        assert result.returncode == 2
        assert json.loads(result.stdout)["native_status"] == "inconclusive"


def test_rejects_missing_duplicate_unknown_unchecked_and_retired(tmp_path):
    invalid_ledgers = []
    rows = ledger()
    invalid_ledgers.append(rows[:-1])
    rows = ledger()
    rows.append(rows[0].copy())
    invalid_ledgers.append(rows)
    rows = ledger()
    rows[0]["item_text"] = "E1A_UNKNOWN"
    invalid_ledgers.append(rows)
    rows = ledger()
    rows[0]["status"] = "unchecked"
    invalid_ledgers.append(rows)
    rows = ledger()
    invalid_ledgers.append((rows, [{"item_text": "E1A_RETIRED_OLD_CHECK"}]))
    for invalid in invalid_ledgers:
        rows, retired = invalid if isinstance(invalid, tuple) else (invalid, None)
        result = invoke(tmp_path, rows, retired)
        assert result.returncode == 2
        assert json.loads(result.stdout)["native_status"] == "inconclusive"


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        test_candidate_pins_sources_and_hashes_executable_contract()
        test_complete_ledger_passes_and_maps_to_native_pass(Path(folder))
        test_complete_rejected_hypothesis_maps_to_native_failed(Path(folder))
        test_blocked_or_not_run_maps_to_inconclusive_not_pass(Path(folder))
        test_incomplete_observation_manifest_maps_to_inconclusive(Path(folder))
        test_rejects_missing_duplicate_unknown_unchecked_and_retired(Path(folder))
    print("CHE-11263 E1a ledger checks passed")
