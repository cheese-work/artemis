"""Fail-closed E1a ledger and evidence-manifest contract."""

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
POSITIVE = EXPECTED - {
    "E1A_CTL_H1_UNRELATED_UPDATE",
    "E1A_CTL_H2_PARENT_TRANSITION",
    "E1A_CTL_H3_BANDWIDTH_ONLY",
    "E1A_CTL_H3_GENUINE_CHANGE",
}
COUNTERS = ("passed", "failed", "inconclusive", "unchecked")
RECORD_STATUSES = frozenset({"passed", "failed", "inconclusive"})
IDENTITY = ("session_id", "run_id", "candidate_sha256", "apk_sha256")
HEX256 = re.compile(r"[0-9a-f]{64}\Z")
ATTEMPT = re.compile(r"[^#\s]+#([1-9][0-9]*)\Z")
SUBSTANTIVE = frozenset({"passed", "failed", "inconclusive"})


class InvalidEvidence(ValueError):
    def __init__(self, reason: str, **details: object):
        super().__init__(reason)
        self.details = details


def _json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _identity(value: object, expected: dict[str, str]) -> None:
    if not isinstance(value, dict):
        raise InvalidEvidence("identity_object_invalid")
    for key in IDENTITY:
        got = value.get(key)
        if not isinstance(got, str) or got != expected[key]:
            raise InvalidEvidence("identity_mismatch")


def _artifact(root: Path, relative: object, digest: object, expected: dict[str, str]) -> object:
    if (
        not isinstance(relative, str)
        or not relative
        or not isinstance(digest, str)
        or not HEX256.fullmatch(digest)
    ):
        raise InvalidEvidence("artifact_reference_invalid")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise InvalidEvidence("artifact_missing_or_outside_root")
    if _sha(path) != digest:
        raise InvalidEvidence("artifact_digest_mismatch")
    data = _json(path)
    _identity(data, expected)
    return data


def _native_status(kind: str, rows: list[dict[str, object]]) -> str:
    known = [r.get("status") for r in rows]
    if any(status == "failed" for status in known) and kind == "assert":
        return "failed"
    substantive = [status for status in known if status in SUBSTANTIVE]
    return substantive[-1] if substantive else "unchecked"


def evaluate(
    ledger_path: Path,
    outcome_path: Path,
    manifest_path: Path,
    *,
    evidence_root: Path,
    expected: dict[str, str],
    mode: str = "measurement",
    token: str | None = None,
) -> tuple[str, int, dict[str, object]]:
    try:
        records = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        outcome, manifest = _json(outcome_path), _json(manifest_path)
        if (
            not isinstance(outcome, dict)
            or not isinstance(manifest, dict)
            or not records
            or any(not isinstance(r, dict) for r in records)
        ):
            raise InvalidEvidence("evidence_shape_invalid")
        if (
            not isinstance(expected, dict)
            or any(not isinstance(expected.get(k), str) or not expected[k] for k in IDENTITY)
            or any(not HEX256.fullmatch(expected[k]) for k in ("candidate_sha256", "apk_sha256"))
        ):
            raise InvalidEvidence("expected_identity_invalid")
        _identity(manifest, expected)
        if any(key in outcome and outcome[key] != expected[key] for key in IDENTITY):
            raise InvalidEvidence("native_outcome_identity_mismatch")
        if mode not in {"measurement", "negative-control"} or (
            mode == "measurement" and token is not None
        ):
            raise InvalidEvidence("mode_or_token_invalid")
        if outcome.get("task_status") != "completed":
            raise InvalidEvidence("native_run_incomplete")
        tests = outcome.get("tests")
        if not isinstance(tests, dict) or any(
            type(tests.get(k)) is not int or tests[k] < 0 for k in (*COUNTERS, "retired")
        ):
            raise InvalidEvidence("native_counters_invalid")
        if tests["retired"] != 0 or tests.get("retired_items") != []:
            raise InvalidEvidence("native_retired_items")
        if manifest.get("schema") != "e1a-observation-v4" or manifest.get("complete") is not True:
            raise InvalidEvidence("manifest_incomplete")
        if _sha(ledger_path) != manifest.get("ledger_sha256") or _sha(outcome_path) != manifest.get(
            "run_outcome_sha256"
        ):
            raise InvalidEvidence("native_digest_mismatch")
        for path in (ledger_path, outcome_path):
            if not path.resolve().is_relative_to(evidence_root.resolve()):
                raise InvalidEvidence("native_artifact_outside_root")

        artifacts = manifest.get("artifacts")
        if not isinstance(artifacts, dict) or set(artifacts) != {
            "ledger",
            "run_outcome",
            *EXPECTED,
        }:
            raise InvalidEvidence("artifact_manifest_incomplete")
        if (
            artifacts["ledger"].get("path") != ledger_path.name
            or artifacts["run_outcome"].get("path") != outcome_path.name
        ):
            raise InvalidEvidence("artifact_identity_path_mismatch")
        for name, path in (("ledger", ledger_path), ("run_outcome", outcome_path)):
            entry = artifacts[name]
            if not isinstance(entry, dict) or entry.get("sha256") != _sha(path):
                raise InvalidEvidence("artifact_digest_mismatch")

        attempts: set[str] = set()
        for row in records:
            match = (
                ATTEMPT.fullmatch(row.get("attempt_id", ""))
                if isinstance(row.get("attempt_id"), str)
                else None
            )
            if not match:
                raise InvalidEvidence("attempt_id_invalid")
            attempts.add(row["attempt_id"])
        pairs: dict[tuple[str, str], list[dict[str, object]]] = {}
        for row in records:
            kind, item = row.get("kind"), row.get("item_text")
            if (
                kind not in {"assert", "verify"}
                or not isinstance(item, str)
                or item not in EXPECTED
            ):
                raise InvalidEvidence("native_item_unknown")
            status = row.get("status")
            if (
                status not in RECORD_STATUSES
                or not isinstance(row.get("evidence"), str)
                or not row["evidence"].strip()
            ):
                raise InvalidEvidence("native_record_invalid")
            pairs.setdefault((kind, item), []).append(row)
        assertions = {item for kind, item in pairs if kind == "assert"}
        if assertions != EXPECTED:
            raise InvalidEvidence("assertion_ids_incomplete")
        resolved = {pair: _native_status(pair[0], rows) for pair, rows in pairs.items()}
        counts = {status: sum(v == status for v in resolved.values()) for status in COUNTERS}
        if any(tests[key] != counts[key] for key in COUNTERS):
            raise InvalidEvidence("native_counter_semantics_mismatch", observed=counts)
        if outcome.get("checker_items") != records:
            raise InvalidEvidence("native_records_disagree")

        observations = manifest.get("observations")
        if not isinstance(observations, dict) or set(observations) != EXPECTED:
            raise InvalidEvidence("observations_incomplete")
        measurements: dict[str, dict[str, object]] = {}
        for item in EXPECTED:
            artifact = artifacts[item]
            if not isinstance(artifact, dict):
                raise InvalidEvidence("artifact_entry_invalid")
            payload = _artifact(
                evidence_root, artifact.get("path"), artifact.get("sha256"), expected
            )
            obs = observations[item]
            if (
                not isinstance(obs, dict)
                or obs.get("status") != "observed"
                or obs.get("artifact") != artifact["path"]
            ):
                raise InvalidEvidence("observation_unavailable_or_unbound")
            if (
                not isinstance(payload, dict)
                or payload.get("assertion_id") != item
                or payload.get("observation") != obs
            ):
                raise InvalidEvidence("observation_artifact_disagrees")
            measurements[item] = obs

        derived = manifest.get("hypothesis_results")
        expected_results = {}
        for item in POSITIVE:
            obs = measurements[item]
            if item == "E1A_H1_LISTENER_DELTA":
                if any(
                    type(obs.get(k)) is not int or obs[k] < 0
                    for k in ("before_listener_count", "after_listener_count")
                ):
                    raise InvalidEvidence("h1_count_invalid")
                if obs["after_listener_count"] < obs["before_listener_count"]:
                    raise InvalidEvidence("h1_count_decreased")
                fields, condition = (
                    ("before_listener_count", "after_listener_count"),
                    lambda a, b: b > a,
                )
            elif item == "E1A_H2_HOST_LIFETIME":
                events = obs.get("host_events")
                if not isinstance(events, list) or not events:
                    raise InvalidEvidence("h2_lifecycle_invalid")
                active: set[str] = set()
                host_ids: set[str] = set()
                parent_owners: set[str] = set()
                stages: set[str] = set()
                overlap = False
                last_ms = -1
                for event in events:
                    if not isinstance(event, dict):
                        raise InvalidEvidence("h2_event_invalid")
                    host_id, stage, action, owner, at_ms = (
                        event.get("host_id"),
                        event.get("stage"),
                        event.get("event"),
                        event.get("parent_owner"),
                        event.get("monotonic_ms"),
                    )
                    if (
                        not isinstance(host_id, str)
                        or not host_id
                        or stage not in {"ready", "running", "complete", "rerun"}
                        or action not in {"attach", "detach", "release"}
                        or not isinstance(owner, str)
                        or not owner
                        or type(at_ms) is not int
                        or at_ms < last_ms
                    ):
                        raise InvalidEvidence("h2_event_invalid")
                    last_ms = at_ms
                    stages.add(stage)
                    host_ids.add(host_id)
                    parent_owners.add(owner)
                    if action == "attach":
                        active.add(host_id)
                    else:
                        active.discard(host_id)
                    overlap = overlap or len(active) > 1
                if stages != {"ready", "running", "complete", "rerun"}:
                    raise InvalidEvidence("h2_stage_coverage_incomplete")
                expected_results[item] = (
                    "supported"
                    if len(host_ids) > 1 or len(parent_owners) > 1 or overlap
                    else "rejected"
                )
                continue
            else:
                if any(
                    type(obs.get(k)) is not bool
                    for k in ("callback_before_render", "render_after_callback")
                ):
                    raise InvalidEvidence("h3_order_invalid")
                fields, condition = (
                    ("callback_before_render", "render_after_callback"),
                    lambda a, b: a is True and b is True,
                )
            if any(field not in obs for field in fields):
                raise InvalidEvidence("hypothesis_measurement_missing", assertion=item)
            actual = condition(*(obs[field] for field in fields))
            expected_results[item] = "supported" if actual else "rejected"
        bandwidth = measurements["E1A_CTL_H3_BANDWIDTH_ONLY"]
        if (
            bandwidth.get("changed_fields") != ["bandwidth"]
            or not isinstance(bandwidth.get("input_signature"), str)
            or not bandwidth["input_signature"].strip()
        ):
            raise InvalidEvidence("bandwidth_only_stimulus_unproven")
        genuine = measurements["E1A_CTL_H3_GENUINE_CHANGE"]
        if any(
            not isinstance(genuine.get(key), str) or not genuine[key].strip()
            for key in ("transport_signature", "validation_loss_signature")
        ):
            raise InvalidEvidence("genuine_change_stimulus_unproven")
        if derived != expected_results:
            raise InvalidEvidence("hypothesis_result_mismatch", derived=expected_results)

        statuses = {item: resolved[("assert", item)] for item in EXPECTED}
        if any(v in {"unchecked", "inconclusive"} for v in statuses.values()):
            raise InvalidEvidence("assertion_incomplete", statuses=statuses)
        failed = sorted(item for item, value in statuses.items() if value == "failed")
        if mode == "negative-control":
            if token not in {
                "E1A_CTL_H1_UNRELATED_UPDATE",
                "E1A_CTL_H2_PARENT_TRANSITION",
                "E1A_CTL_H3_BANDWIDTH_ONLY",
                "E1A_CTL_H3_GENUINE_CHANGE",
            }:
                raise InvalidEvidence("negative_control_token_invalid")
            control = measurements[token]
            if (
                control.get("qualification_token") != token
                or control.get("qualification_purpose") != "deliberate_assertion_failure"
            ):
                raise InvalidEvidence("negative_control_input_unbound")
            if (
                token != "E1A_CTL_H1_UNRELATED_UPDATE"
                or control.get("qualification_expected_update_count") != 10
                or control.get("qualification_actual_update_count") != 11
            ):
                raise InvalidEvidence("negative_control_fault_not_reproduced")
            if failed != [token] or any(v != "passed" for k, v in statuses.items() if k != token):
                raise InvalidEvidence("negative_control_assertion_contract", failed=failed)
            return (
                "failed",
                1,
                {
                    "reason": "intended_negative_control",
                    "attempts": sorted(attempts),
                    "failed": token,
                },
            )
        if failed:
            return (
                "failed",
                1,
                {
                    "reason": "completed_assertion_failure",
                    "attempts": sorted(attempts),
                    "failed_assertions": failed,
                    "hypothesis_results": expected_results,
                },
            )
        return (
            "passed",
            0,
            {
                "reason": "complete_measurement",
                "attempts": sorted(attempts),
                "hypothesis_results": expected_results,
                "failed_assertions": [],
            },
        )
    except Exception as exc:
        details = exc.details if isinstance(exc, InvalidEvidence) else {}
        return "inconclusive", 2, {"reason": str(exc) or "malformed_evidence", **details}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("ledger", "run-outcome", "observation-manifest", "evidence-root"):
        parser.add_argument(f"--{arg}", type=Path, required=True)
    for key in IDENTITY:
        parser.add_argument(f"--expected-{key.replace('_', '-')}", required=True)
    parser.add_argument(
        "--expect", choices=("measurement", "negative-control"), default="measurement"
    )
    parser.add_argument("--token")
    args = parser.parse_args()
    expected = {key: getattr(args, f"expected_{key}") for key in IDENTITY}
    status, code, details = evaluate(
        args.ledger,
        args.run_outcome,
        args.observation_manifest,
        evidence_root=args.evidence_root,
        expected=expected,
        mode=args.expect,
        token=args.token,
    )
    print(json.dumps({"native_status": status, **details}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
