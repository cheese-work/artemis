"""Fail-closed E1a ledger and observation-manifest contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

EXPECTED = frozenset(
    {
        "E1A_H1_LISTENER_DELTA",
        "E1A_H2_HOST_LIFETIME",
        "E1A_H3_CALLBACK_BOUNDARY",
        "E1A_CTL_H1_UNRELATED_UPDATE",
        "E1A_CTL_H2_PARENT_TRANSITION",
        "E1A_CTL_H3_BANDWIDTH_ONLY",
        "E1A_CTL_H3_GENUINE_CHANGE",
    }
)
POSITIVE = frozenset({"E1A_H1_LISTENER_DELTA", "E1A_H2_HOST_LIFETIME", "E1A_H3_CALLBACK_BOUNDARY"})
CONTROL = EXPECTED - POSITIVE
FINAL = re.compile(r"final#([1-9][0-9]*)\Z")
IDENTITY = ("session_id", "run_id", "candidate_sha256", "apk_sha256")
COUNTERS = ("passed", "failed", "inconclusive", "unchecked")


def _invalid(reason: str, **details: object) -> tuple[str, int, dict[str, object]]:
    return "inconclusive", 2, {"reason": reason, **details}


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def evaluate(
    ledger_path: Path,
    outcome_path: Path,
    manifest_path: Path,
    mode: str = "measurement",
    token: str | None = None,
) -> tuple[str, int, dict[str, object]]:
    try:
        records = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        outcome, manifest = _read_json(outcome_path), _read_json(manifest_path)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return _invalid("malformed_or_missing_evidence")
    if (
        not records
        or any(not isinstance(row, dict) for row in records)
        or not isinstance(outcome, dict)
        or not isinstance(manifest, dict)
    ):
        return _invalid("malformed_or_empty_evidence")
    tests = outcome.get("tests")
    if outcome.get("task_status") != "completed" or not isinstance(tests, dict):
        return _invalid("native_run_incomplete")
    if any(type(tests.get(name)) is not int or tests[name] < 0 for name in COUNTERS):
        return _invalid("native_counters_invalid")
    if tests.get("retired_items") != []:
        return _invalid("native_retired_items")
    if type(tests.get("retired", 0)) is not int or tests.get("retired", 0) != 0:
        return _invalid("native_retired_count")
    if any(not isinstance(manifest.get(key), str) or not manifest[key].strip() for key in IDENTITY):
        return _invalid("manifest_identity_missing")
    # Native run_outcome.json does not carry invocation identity. Its exact
    # digest is bound in this manifest; if a runner version adds identity
    # fields, require those fields to agree as well.
    if any(key in outcome and outcome[key] != manifest[key] for key in IDENTITY):
        return _invalid("run_identity_mismatch")
    observations = manifest.get("observations")
    required = manifest.get("required_assertions")
    if (
        manifest.get("schema") != "e1a-observation-v3"
        or type(manifest.get("complete")) is not bool
        or manifest["complete"] is not True
    ):
        return _invalid("observation_manifest_incomplete")
    if (
        not isinstance(required, list)
        or set(required) != EXPECTED
        or len(required) != len(EXPECTED)
        or not isinstance(observations, dict)
        or set(observations) != EXPECTED
    ):
        return _invalid("observation_fields_incomplete")
    if (
        manifest.get("ledger_sha256") != hashlib.sha256(ledger_path.read_bytes()).hexdigest()
        or manifest.get("run_outcome_sha256")
        != hashlib.sha256(outcome_path.read_bytes()).hexdigest()
    ):
        return _invalid("artifact_digest_mismatch")
    for key, value in observations.items():
        if not isinstance(value, dict) or value.get("status") not in {
            "observed",
            "blocked",
            "not_run",
        }:
            return _invalid("observation_status_invalid", assertion=key)
        if value["status"] == "observed" and (
            not isinstance(value.get("artifact"), str) or not value["artifact"]
        ):
            return _invalid("observation_artifact_missing", assertion=key)

    attempts: dict[int, str] = {}
    for row in records:
        attempt = row.get("attempt_id")
        if not isinstance(attempt, str):
            return _invalid("attempt_id_invalid")
        if attempt.startswith("final#"):
            match = FINAL.fullmatch(attempt)
            if not match:
                return _invalid("attempt_id_invalid")
            attempts[int(match.group(1))] = attempt
    if not attempts:
        return _invalid("final_attempt_missing")
    final_id = attempts[max(attempts)]
    # Every native assert/verify record for expected IDs participates in status resolution.
    relevant = [
        r for r in records if r["attempt_id"] == final_id and r.get("kind") in {"assert", "verify"}
    ]
    by_id: dict[str, list[dict[str, object]]] = {key: [] for key in EXPECTED}
    assertion_counts = {key: 0 for key in EXPECTED}
    for row in relevant:
        if row.get("item_text") not in EXPECTED:
            return _invalid("ledger_unknown_item")
        if row.get("kind") not in {"assert", "verify"}:
            return _invalid("expected_item_wrong_kind")
        by_id[row["item_text"]].append(row)
        assertion_counts[row["item_text"]] += row.get("kind") == "assert"
    missing = sorted(key for key, rows in by_id.items() if not rows)
    duplicate = sorted(key for key in EXPECTED if assertion_counts[key] != 1)
    if missing or duplicate:
        return _invalid("ledger_cardinality_identity", missing=missing, duplicate=duplicate)
    statuses: dict[str, str] = {}
    for key, rows in by_id.items():
        row_statuses = [row.get("status") for row in rows]
        if any(
            not isinstance(status, str)
            or status not in {"passed", "failed", "inconclusive", "unchecked"}
            for status in row_statuses
        ):
            return _invalid("ledger_status_invalid", assertion=key)
        if any(
            not isinstance(row.get("evidence"), str) or not row["evidence"].strip() for row in rows
        ):
            return _invalid("assertion_evidence_missing", assertion=key)
        statuses[key] = (
            "failed"
            if "failed" in row_statuses
            else "inconclusive"
            if "inconclusive" in row_statuses
            else "unchecked"
            if "unchecked" in row_statuses
            else "passed"
        )
    observed_counts = {
        name: sum(status == name for status in statuses.values()) for name in COUNTERS
    }
    if any(tests[name] != observed_counts[name] for name in COUNTERS):
        return _invalid("native_ledger_counter_mismatch", observed=observed_counts)
    if any(status != "observed" for status in (observations[key]["status"] for key in EXPECTED)):
        return _invalid("required_observation_unavailable")
    if any(status in {"inconclusive", "unchecked"} for status in statuses.values()):
        return _invalid("assertion_inconclusive")

    if mode == "negative-control":
        if not isinstance(token, str) or token not in EXPECTED:
            return _invalid("negative_control_token_invalid")
        failed = {key for key, status in statuses.items() if status == "failed"}
        if failed != {token} or any(statuses[key] != "passed" for key in EXPECTED - {token}):
            return _invalid("negative_control_assertion_contract", failed=sorted(failed))
        return (
            "failed",
            1,
            {"reason": "intended_negative_control", "final_attempt_id": final_id, "failed": token},
        )
    if mode != "measurement":
        return _invalid("mode_invalid")
    failed = sorted(key for key, status in statuses.items() if status == "failed")
    hypothesis = manifest.get("hypothesis_results")
    if (
        not isinstance(hypothesis, dict)
        or set(hypothesis) != POSITIVE
        or any(v not in {"supported", "rejected"} for v in hypothesis.values())
    ):
        return _invalid("hypothesis_results_incomplete")
    if failed:
        return (
            "failed",
            1,
            {
                "reason": "completed_assertion_failure",
                "final_attempt_id": final_id,
                "hypothesis_results": hypothesis,
                "failed_assertions": failed,
            },
        )
    return (
        "passed",
        0,
        {
            "reason": "complete_measurement",
            "final_attempt_id": final_id,
            "hypothesis_results": hypothesis,
            "failed_assertions": [],
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--run-outcome", type=Path, required=True)
    parser.add_argument("--observation-manifest", type=Path, required=True)
    parser.add_argument(
        "--expect", choices=("measurement", "negative-control"), default="measurement"
    )
    parser.add_argument("--token")
    args = parser.parse_args()
    try:
        status, code, details = evaluate(
            args.ledger, args.run_outcome, args.observation_manifest, args.expect, args.token
        )
    except Exception:
        status, code, details = _invalid("adapter_internal_validation_error")
    print(json.dumps({"native_status": status, **details}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
