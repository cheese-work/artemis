"""Enforce CHE-11263 E1a's exact native assertion ledger and exit contract."""

from __future__ import annotations

import argparse
import json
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


def evaluate(
    ledger_path: Path, outcome_path: Path, observation_path: Path
) -> tuple[str, int, dict[str, object]]:
    try:
        records = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        observation = json.loads(observation_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "inconclusive", 2, {"reason": "malformed_or_missing_evidence"}
    if (
        not records
        or any(not isinstance(row, dict) for row in records)
        or not isinstance(outcome, dict)
        or not isinstance(observation, dict)
    ):
        return "inconclusive", 2, {"reason": "malformed_or_empty_evidence"}
    if observation.get("complete") is not True:
        return "inconclusive", 2, {"reason": "observation_incomplete"}
    finals = []
    for row in records:
        attempt = row.get("attempt_id")
        if isinstance(attempt, str) and attempt.startswith("final#"):
            try:
                number = int(attempt[6:])
                if number < 1 or str(number) != attempt[6:]:
                    raise ValueError
                finals.append((number, attempt))
            except ValueError:
                return "inconclusive", 2, {"reason": "invalid_attempt_id"}
    if not finals:
        return "inconclusive", 2, {"reason": "final_attempt_missing"}
    latest = max(finals)[1]
    assertions = [
        row for row in records if row.get("attempt_id") == latest and row.get("kind") == "assert"
    ]
    by_id: dict[str, list[dict[str, object]]] = {}
    for row in assertions:
        item = row.get("item_text")
        if not isinstance(item, str):
            return "inconclusive", 2, {"reason": "assertion_id_missing"}
        by_id.setdefault(item, []).append(row)
    unknown = sorted(set(by_id) - EXPECTED)
    missing = sorted(EXPECTED - set(by_id))
    duplicate = sorted(item for item, rows in by_id.items() if len(rows) != 1)
    retired = (
        outcome.get("tests", {}).get("retired_items", [])
        if isinstance(outcome.get("tests"), dict)
        else None
    )
    if unknown or missing or duplicate or not isinstance(retired, list) or retired:
        return (
            "inconclusive",
            2,
            {
                "reason": "ledger_cardinality_identity_or_retirement",
                "missing": missing,
                "duplicate": duplicate,
                "unknown": unknown,
                "retired": retired if isinstance(retired, list) else "invalid_retired_items",
            },
        )
    inconclusive = []
    failed = []
    for item, rows in by_id.items():
        status = rows[0].get("status")
        if status in {"inconclusive", "unchecked"}:
            inconclusive.append(item)
        elif status == "failed":
            failed.append(item)
        elif status != "passed":
            return "inconclusive", 2, {"reason": "invalid_status", "assertion": item}
    if inconclusive:
        return (
            "inconclusive",
            2,
            {"reason": "blocked_not_run_or_incomplete", "assertions": sorted(inconclusive)},
        )
    if failed:
        return (
            "failed",
            1,
            {"reason": "hypothesis_rejected_or_control_failed", "failed": sorted(failed)},
        )
    return "passed", 0, {"reason": "all_assertions_passed"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--run-outcome", type=Path, required=True)
    parser.add_argument("--observation-manifest", type=Path, required=True)
    args = parser.parse_args()
    status, code, details = evaluate(args.ledger, args.run_outcome, args.observation_manifest)
    print(json.dumps({"native_status": status, **details}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
