"""Fail-closed E1a ledger and evidence-manifest contract (v16)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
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
    # Mirrors pinned artemis.graph.checkpoints.resolve_item_status.
    substantive = [r.get("status") for r in rows if r.get("status") in SUBSTANTIVE]
    if kind == "assert" and "failed" in substantive:
        return "failed"
    return substantive[-1] if substantive else "unchecked"


def evaluate(
    ledger_path: Path,
    outcome_path: Path,
    manifest_path: Path,
    *,
    evidence_root: Path,
    expected: dict[str, str],
    expected_comparator_sha256: str,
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
        if not isinstance(expected_comparator_sha256, str) or not HEX256.fullmatch(
            expected_comparator_sha256
        ):
            raise InvalidEvidence("expected_comparator_invalid")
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
        if manifest.get("schema") != "e1a-observation-v16" or manifest.get("complete") is not True:
            raise InvalidEvidence("manifest_incomplete")
        allowed_manifest = {
            *IDENTITY,
            "schema",
            "complete",
            "ledger_sha256",
            "run_outcome_sha256",
            "artifacts",
            "observations",
            "hypothesis_results",
            "mode",
            "fault",
        }
        if set(manifest) != allowed_manifest:
            raise InvalidEvidence("manifest_fields_unknown_or_missing")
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
        if any(not isinstance(artifacts[key], dict) for key in ("ledger", "run_outcome")):
            raise InvalidEvidence("native_artifact_entry_invalid")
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
            if kind != "assert" or not isinstance(item, str) or item not in EXPECTED:
                raise InvalidEvidence("native_item_unknown_or_non_assert")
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
        verdict_evidence: dict[str, str] = {}
        for item in EXPECTED:
            artifact = artifacts[item]
            if not isinstance(artifact, dict):
                raise InvalidEvidence("artifact_entry_invalid")
            if set(artifact) != {"path", "sha256"}:
                raise InvalidEvidence("artifact_fields_invalid")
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
                or set(payload) != {*IDENTITY, "assertion_id", "observation"}
                or payload.get("assertion_id") != item
                or payload.get("observation") != obs
            ):
                raise InvalidEvidence("observation_artifact_disagrees")
            expected_fields = {
                "E1A_H1_LISTENER_DELTA": {"status", "artifact", "checkpoints"},
                "E1A_H2_HOST_LIFETIME": {
                    "status",
                    "artifact",
                    "host_events",
                    "clock_samples",
                    "clock_uncertainty_ms",
                    "transition_hosts",
                    "transition_window_ms",
                    "transition_overlap_ms",
                },
                "E1A_H3_CALLBACK_BOUNDARY": {
                    "status",
                    "artifact",
                    "callback_signature",
                    "filter_result",
                    "downstream_emission",
                    "visible_state",
                    "comparator_sha256",
                    "comparator_callback_signature",
                    "callback_before_render",
                    "render_after_callback",
                },
                "E1A_CTL_H1_UNRELATED_UPDATE": {
                    "status",
                    "artifact",
                    "control_complete",
                    "updates",
                    "expected_updates",
                    "route_id",
                    "ad_id",
                    "view_id",
                    "observer_id",
                },
                "E1A_CTL_H2_PARENT_TRANSITION": {
                    "status",
                    "artifact",
                    "control_complete",
                    "expected_parent_change",
                    "host_events",
                },
                "E1A_CTL_H3_BANDWIDTH_ONLY": {
                    "status",
                    "artifact",
                    "changed_fields",
                    "input_signature",
                    "stimulus_sha256",
                    "filter_result",
                    "downstream_emission",
                    "visible_state",
                },
                "E1A_CTL_H3_GENUINE_CHANGE": {
                    "status",
                    "artifact",
                    "transport_signature",
                    "validation_loss_signature",
                    "transport_sha256",
                    "validation_loss_sha256",
                    "filter_result",
                    "downstream_emission",
                    "visible_state",
                },
            }[item]
            if item == "E1A_CTL_H1_UNRELATED_UPDATE" and mode == "negative-control":
                expected_fields |= {"stimulus", "stimulus_sha256"}
            if set(obs) != expected_fields:
                raise InvalidEvidence("observation_fields_unknown_or_missing", assertion=item)
            measurements[item] = obs
            verdict_evidence[item] = f"{artifact['path']}#sha256={artifact['sha256']}"
            item_rows = [
                row
                for (kind, item_text), group in pairs.items()
                if item_text == item
                for row in group
            ]
            if any(row.get("evidence") != verdict_evidence[item] for row in item_rows):
                raise InvalidEvidence("native_verdict_not_bound_to_observation", assertion=item)

        derived = manifest.get("hypothesis_results")
        expected_results = {}
        for item in POSITIVE:
            obs = measurements[item]
            if item == "E1A_H1_LISTENER_DELTA":
                checkpoints = obs.get("checkpoints")
                if not isinstance(checkpoints, list) or len(checkpoints) != 4:
                    raise InvalidEvidence("h1_count_invalid")
                if [c.get("updates") for c in checkpoints if isinstance(c, dict)] != [
                    0,
                    10,
                    100,
                    1000,
                ]:
                    raise InvalidEvidence("h1_checkpoint_sequence_invalid")
                if len([c for c in checkpoints if isinstance(c, dict)]) != 4:
                    raise InvalidEvidence("h1_checkpoint_shape_invalid")
                identities = {
                    tuple(c.get(k) for k in ("route_id", "ad_id", "view_id", "observer_id"))
                    for c in checkpoints
                }
                if any(not all(isinstance(v, str) and v for v in ident) for ident in identities):
                    raise InvalidEvidence("h1_identity_missing")
                counts = []
                for checkpoint in checkpoints:
                    if set(checkpoint) != {
                        "updates",
                        "global_layout_listener_count",
                        "scroll_listener_count",
                        "settled",
                        "route_id",
                        "ad_id",
                        "view_id",
                        "observer_id",
                        "lifecycle_counts",
                    }:
                        raise InvalidEvidence("h1_checkpoint_fields_invalid")
                    count = (
                        checkpoint.get("global_layout_listener_count"),
                        checkpoint.get("scroll_listener_count"),
                    )
                    if (
                        any(type(value) is not int or value < 0 for value in count)
                        or checkpoint.get("settled") is not True
                    ):
                        raise InvalidEvidence("h1_listener_count_unsettled")
                    lifecycle = checkpoint.get("lifecycle_counts")
                    if (
                        not isinstance(lifecycle, dict)
                        or set(lifecycle)
                        != {
                            "bind",
                            "create",
                            "attach",
                            "detach",
                            "release",
                        }
                        or any(type(value) is not int or value < 0 for value in lifecycle.values())
                    ):
                        raise InvalidEvidence("h1_lifecycle_counts_incomplete")
                    if any(lifecycle[key] == 0 for key in ("bind", "create", "attach")):
                        raise InvalidEvidence("h1_lifecycle_checkpoint_empty")
                    if (
                        lifecycle["detach"] > lifecycle["attach"]
                        or lifecycle["release"] > lifecycle["attach"]
                    ):
                        raise InvalidEvidence("h1_lifecycle_checkpoint_impossible")
                    counts.append(count)
                expected_results[item] = (
                    "supported"
                    if any(
                        newer > older
                        for before, after in zip(counts, counts[1:])
                        for older, newer in zip(before, after)
                    )
                    else "rejected"
                )
                continue
            elif item == "E1A_H2_HOST_LIFETIME":
                events = obs.get("host_events")
                if not isinstance(events, list) or not events:
                    raise InvalidEvidence("h2_lifecycle_invalid")
                active: dict[str, tuple[str, str, str]] = {}
                last_identity: dict[str, tuple[str, str, str]] = {}
                pending_release: dict[str, tuple[str, str, str]] = {}
                host_ids: set[str] = set()
                parent_owners: set[str] = set()
                parent_ids: set[str] = set()
                view_ids: set[str] = set()
                stages: list[str] = []
                stage_order = {
                    name: index
                    for index, name in enumerate(("ready", "running", "complete", "rerun"))
                }
                previous_stage = -1
                last_ms = -1
                intervals: dict[str, list[tuple[int, int]]] = {}
                interval_records: list[tuple[str, int, int, str, str]] = []
                opened: dict[str, tuple[int, str]] = {}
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
                    view_id = event.get("view_id")
                    parent_id = event.get("parent_id")
                    if (
                        not isinstance(view_id, str)
                        or not view_id
                        or not isinstance(parent_id, str)
                        or not parent_id
                    ):
                        raise InvalidEvidence("h2_ownership_identity_missing")
                    last_ms = at_ms
                    if stage_order[stage] < previous_stage:
                        raise InvalidEvidence("h2_stage_order_invalid")
                    previous_stage = stage_order[stage]
                    if not stages or stages[-1] != stage:
                        stages.append(stage)
                    host_ids.add(host_id)
                    parent_owners.add(owner)
                    parent_ids.add(parent_id)
                    view_ids.add(view_id)
                    if action == "attach":
                        if host_id in active:
                            raise InvalidEvidence("h2_duplicate_attach")
                        if host_id in pending_release:
                            raise InvalidEvidence("h2_release_missing_before_attach")
                        identity = (view_id, parent_id, owner)
                        last_identity[host_id] = identity
                        active[host_id] = identity
                        opened[host_id] = (at_ms, stage)
                    elif action == "detach" and host_id not in active:
                        raise InvalidEvidence("h2_detach_without_attach")
                    elif action == "release" and host_id not in active:
                        identity = (view_id, parent_id, owner)
                        if (
                            pending_release.get(host_id) != identity
                            or last_identity.get(host_id) != identity
                        ):
                            raise InvalidEvidence("h2_release_identity_mismatch")
                        del pending_release[host_id]
                    else:
                        if active.get(host_id) != (view_id, parent_id, owner):
                            raise InvalidEvidence("h2_lifecycle_identity_mismatch")
                        opened_at, opened_stage = opened.pop(host_id)
                        intervals.setdefault(host_id, []).append((opened_at, at_ms))
                        interval_records.append((host_id, opened_at, at_ms, opened_stage, stage))
                        del active[host_id]
                        identity = (view_id, parent_id, owner)
                        if action == "detach":
                            pending_release[host_id] = identity
                        else:
                            last_identity[host_id] = identity
                if stages != ["ready", "running", "complete", "rerun"]:
                    raise InvalidEvidence("h2_stage_coverage_incomplete")
                if active:
                    raise InvalidEvidence("h2_lifecycle_not_closed")
                samples = obs.get("clock_samples")
                if (
                    not isinstance(samples, list)
                    or len(samples) < 2
                    or any(
                        not isinstance(s, dict)
                        or set(s) != {"host_ms", "device_ms"}
                        or any(type(s[k]) is not int or s[k] < 0 for k in ("host_ms", "device_ms"))
                        for s in samples
                    )
                ):
                    raise InvalidEvidence("h2_clock_samples_missing")
                offsets = [s["host_ms"] - s["device_ms"] for s in samples]
                uncertainty = max(offsets) - min(offsets)
                event_span = (
                    min(event["monotonic_ms"] for event in events),
                    max(event["monotonic_ms"] for event in events),
                )
                if (
                    min(s["device_ms"] for s in samples) > event_span[0]
                    or max(s["device_ms"] for s in samples) < event_span[1]
                ):
                    raise InvalidEvidence("h2_clock_samples_do_not_bracket_events")
                if (
                    type(obs.get("clock_uncertainty_ms")) not in (int, float)
                    or not math.isfinite(obs["clock_uncertainty_ms"])
                    or obs["clock_uncertainty_ms"] < 0
                    or obs["clock_uncertainty_ms"] > 50
                    or obs["clock_uncertainty_ms"] != uncertainty
                    or uncertainty > 50
                ):
                    raise InvalidEvidence("h2_clock_uncertainty_invalid")
                transition_hosts = obs.get("transition_hosts")
                if (
                    not isinstance(transition_hosts, list)
                    or not transition_hosts
                    or any(not isinstance(host, str) or not host for host in transition_hosts)
                    or transition_hosts != sorted(set(transition_hosts))
                    or not set(transition_hosts).issubset(host_ids)
                ):
                    raise InvalidEvidence("h2_transition_hosts_incomplete")
                intervals_all = [span for spans in intervals.values() for span in spans]
                if not intervals_all:
                    raise InvalidEvidence("h2_intervals_missing")
                running_events = [e["monotonic_ms"] for e in events if e["stage"] == "running"]
                complete_events = [e["monotonic_ms"] for e in events if e["stage"] == "complete"]
                handover_start = min(running_events, default=0)
                handover_end = max(complete_events, default=0)
                if handover_end < handover_start:
                    raise InvalidEvidence("h2_running_complete_handover_missing")
                scoped_intervals = {
                    host: [
                        (max(start, handover_start), min(end, handover_end))
                        for start, end in spans
                        if max(start, handover_start) <= min(end, handover_end)
                    ]
                    for host, spans in intervals.items()
                }
                # Union touching lifetimes before measuring overlap: lifecycle
                # bookkeeping at the same instant cannot fragment occupancy.
                merged: dict[str, list[tuple[int, int]]] = {}
                for host, spans in scoped_intervals.items():
                    merged[host] = []
                    for start, end in sorted(spans):
                        if merged[host] and start <= merged[host][-1][1]:
                            merged[host][-1] = (merged[host][-1][0], max(end, merged[host][-1][1]))
                        else:
                            merged[host].append((start, end))
                in_range_hosts = {
                    host
                    for host, spans in intervals.items()
                    if any(start <= handover_end and end >= handover_start for start, end in spans)
                }
                # Also include hosts at an adjacent-stage boundary gap. Stage
                # dwell before/after the measured window is not included.
                lifecycle_union: list[dict[str, object]] = []
                for host, start, end, start_stage, end_stage in sorted(
                    interval_records, key=lambda row: (row[1], -row[2], row[0])
                ):
                    if lifecycle_union and start <= lifecycle_union[-1]["end"]:
                        current = lifecycle_union[-1]
                        current["hosts"].add(host)
                        current["start"] = min(current["start"], start)
                        if end > current["end"]:
                            current["end"] = end
                            current["end_stage"] = end_stage
                    else:
                        lifecycle_union.append(
                            {
                                "start": start,
                                "end": end,
                                "start_stage": start_stage,
                                "end_stage": end_stage,
                                "hosts": {host},
                            }
                        )
                boundary_gaps: list[int] = []
                boundary_hosts: set[str] = set()
                for left, right in zip(lifecycle_union, lifecycle_union[1:]):
                    if stage_order[right["start_stage"]] > stage_order[left["end_stage"]]:
                        boundary_gaps.append(right["start"] - left["end"])
                        boundary_hosts.update(left["hosts"])
                        boundary_hosts.update(right["hosts"])
                in_range_hosts.update(boundary_hosts)
                # A same-stage lifetime can overlap a boundary-crossing host
                # without intersecting the Running-to-Complete window itself.
                # It is still observed handover evidence and must be declared.
                for left_index, left in enumerate(interval_records):
                    left_host, left_start, left_end, left_start_stage, left_end_stage = left
                    left_crosses_boundary = (
                        stage_order[left_end_stage] > stage_order[left_start_stage]
                    )
                    for right in interval_records[left_index + 1 :]:
                        right_host, right_start, right_end, right_start_stage, right_end_stage = (
                            right
                        )
                        right_crosses_boundary = (
                            stage_order[right_end_stage] > stage_order[right_start_stage]
                        )
                        if (
                            left_host != right_host
                            and (left_crosses_boundary or right_crosses_boundary)
                            and min(left_end, right_end) > max(left_start, right_start)
                        ):
                            in_range_hosts.update((left_host, right_host))
                if set(transition_hosts) != in_range_hosts:
                    raise InvalidEvidence(
                        "h2_transition_hosts_incomplete",
                        declared_hosts=transition_hosts,
                        observed_hosts=sorted(in_range_hosts),
                    )
                overlap_ms = 0
                hosts_in_range = sorted(in_range_hosts)
                # Running-to-Complete overlap is measured in the clipped window
                # above. Also retain overlap from any lifetime that crosses a
                # required lifecycle boundary; endpoint stage tags can place the
                # overlap before the first Running event or after the last
                # Complete event without making that transition evidence vanish.
                for left_index, left in enumerate(interval_records):
                    left_host, left_start, left_end, left_start_stage, left_end_stage = left
                    left_crosses_boundary = (
                        stage_order[left_end_stage] > stage_order[left_start_stage]
                    )
                    for right in interval_records[left_index + 1 :]:
                        right_host, right_start, right_end, right_start_stage, right_end_stage = (
                            right
                        )
                        if left_host == right_host:
                            continue
                        right_crosses_boundary = (
                            stage_order[right_end_stage] > stage_order[right_start_stage]
                        )
                        if not (left_crosses_boundary or right_crosses_boundary):
                            continue
                        overlap_ms = max(
                            overlap_ms,
                            min(left_end, right_end) - max(left_start, right_start),
                        )
                for index, left_host in enumerate(hosts_in_range):
                    for right_host in hosts_in_range[index + 1 :]:
                        for left_start, left_end in merged[left_host]:
                            for right_start, right_end in merged[right_host]:
                                overlap_ms = max(
                                    overlap_ms,
                                    min(left_end, right_end) - max(left_start, right_start),
                                )
                if not running_events or not complete_events:
                    raise InvalidEvidence("h2_running_complete_handover_missing")
                # Measure gaps between adjacent occupied portions of the union.
                occupied = sorted(
                    (span for spans in merged.values() for span in spans),
                    key=lambda span: (span[0], -span[1]),
                )
                union: list[tuple[int, int]] = []
                for start, end in occupied:
                    if union and start <= union[-1][1]:
                        union[-1] = (union[-1][0], max(union[-1][1], end))
                    else:
                        union.append((start, end))
                handover_windows = [
                    start - previous_end for (_, previous_end), (start, _) in zip(union, union[1:])
                ]
                handover_windows.extend(boundary_gaps)
                if not handover_windows:
                    handover_windows.append(0)
                handover_window_ms = max(handover_windows, default=0)
                window_ms = obs.get("transition_window_ms")
                if type(window_ms) is not int:
                    raise InvalidEvidence("h2_transition_window_type_invalid")
                if handover_window_ms > 350 - uncertainty:
                    raise InvalidEvidence(
                        "h2_transition_window_overrun",
                        measured_ms=handover_window_ms,
                        maximum_ms=max(0, 350 - uncertainty),
                        clock_uncertainty_ms=uncertainty,
                    )
                if window_ms != handover_window_ms:
                    raise InvalidEvidence(
                        "h2_transition_window_declaration_mismatch",
                        measured_ms=handover_window_ms,
                        declared_ms=window_ms,
                        maximum_ms=max(0, 350 - uncertainty),
                        clock_uncertainty_ms=uncertainty,
                    )
                declared_overlap = obs.get("transition_overlap_ms")
                if type(declared_overlap) is not int:
                    raise InvalidEvidence("h2_transition_overlap_type_invalid")
                if overlap_ms > 350 - uncertainty:
                    raise InvalidEvidence(
                        "h2_transition_overlap_overrun",
                        measured_ms=overlap_ms,
                        maximum_ms=max(0, 350 - uncertainty),
                        clock_uncertainty_ms=uncertainty,
                    )
                if declared_overlap != overlap_ms:
                    raise InvalidEvidence(
                        "h2_transition_overlap_declaration_mismatch",
                        measured_ms=overlap_ms,
                        declared_ms=declared_overlap,
                        maximum_ms=max(0, 350 - uncertainty),
                        clock_uncertainty_ms=uncertainty,
                    )
                expected_results[item] = (
                    "supported"
                    if len({e["parent_owner"] for e in events if e["host_id"] in in_range_hosts})
                    > 1
                    or len({e["parent_id"] for e in events if e["host_id"] in in_range_hosts}) > 1
                    or overlap_ms > 0
                    else "rejected"
                )
                continue
            else:
                if any(
                    not isinstance(obs.get(k), str) or not obs[k].strip()
                    for k in (
                        "callback_signature",
                        "filter_result",
                        "downstream_emission",
                        "visible_state",
                        "comparator_sha256",
                        "comparator_callback_signature",
                    )
                ):
                    raise InvalidEvidence("h3_observation_incomplete")
                if not HEX256.fullmatch(obs["comparator_sha256"]):
                    raise InvalidEvidence("h3_comparator_hash_invalid")
                if obs["comparator_sha256"] != expected_comparator_sha256:
                    raise InvalidEvidence("h3_comparator_pin_mismatch")
                if any(
                    type(obs.get(k)) is not bool
                    for k in ("callback_before_render", "render_after_callback")
                ):
                    raise InvalidEvidence("h3_order_invalid")
                vocab = {
                    "filter_result": {"accepted", "ignored"},
                    "downstream_emission": {"emitted", "none"},
                    "visible_state": {"updated", "unchanged"},
                }
                if any(obs[key] not in values for key, values in vocab.items()):
                    raise InvalidEvidence("h3_vocabulary_unknown")
                expected_results[item] = (
                    "supported"
                    if obs["callback_before_render"] is True
                    and obs["render_after_callback"] is True
                    and obs["callback_signature"] == obs["comparator_callback_signature"]
                    and obs["filter_result"] == "accepted"
                    and obs["downstream_emission"] == "emitted"
                    and obs["visible_state"] == "updated"
                    else "rejected"
                )
        bandwidth = measurements["E1A_CTL_H3_BANDWIDTH_ONLY"]
        if (
            bandwidth.get("changed_fields") != ["bandwidth"]
            or not isinstance(bandwidth.get("input_signature"), str)
            or not bandwidth["input_signature"].strip()
            or not isinstance(bandwidth.get("stimulus_sha256"), str)
            or not HEX256.fullmatch(bandwidth["stimulus_sha256"])
            or not all(
                isinstance(bandwidth.get(k), str) and bandwidth[k].strip()
                for k in ("filter_result", "downstream_emission", "visible_state")
            )
        ):
            raise InvalidEvidence("bandwidth_only_stimulus_unproven")
        if (
            bandwidth["filter_result"] not in {"accepted", "ignored"}
            or bandwidth["downstream_emission"] not in {"emitted", "none"}
            or bandwidth["visible_state"] not in {"updated", "unchanged"}
        ):
            raise InvalidEvidence("h3_vocabulary_unknown", assertion="E1A_CTL_H3_BANDWIDTH_ONLY")
        genuine = measurements["E1A_CTL_H3_GENUINE_CHANGE"]
        if any(
            not isinstance(genuine.get(key), str) or not genuine[key].strip()
            for key in ("transport_signature", "validation_loss_signature")
        ):
            raise InvalidEvidence("genuine_change_stimulus_unproven")
        if any(
            not isinstance(genuine.get(key), str) or not HEX256.fullmatch(genuine[key])
            for key in ("transport_sha256", "validation_loss_sha256")
        ):
            raise InvalidEvidence("genuine_change_digest_invalid")
        if (
            genuine["transport_sha256"] == genuine["validation_loss_sha256"]
            or genuine["transport_signature"] == genuine["validation_loss_signature"]
            or bandwidth["stimulus_sha256"]
            in {genuine["transport_sha256"], genuine["validation_loss_sha256"]}
        ):
            raise InvalidEvidence("genuine_change_captures_not_distinct")
        if any(
            not isinstance(genuine.get(k), str) or not genuine[k].strip()
            for k in ("filter_result", "downstream_emission", "visible_state")
        ):
            raise InvalidEvidence("genuine_change_observation_incomplete")
        if (
            genuine["filter_result"] not in {"accepted", "ignored"}
            or genuine["downstream_emission"] not in {"emitted", "none"}
            or genuine["visible_state"] not in {"updated", "unchanged"}
        ):
            raise InvalidEvidence("h3_vocabulary_unknown", assertion="E1A_CTL_H3_GENUINE_CHANGE")
        for item in ("E1A_CTL_H1_UNRELATED_UPDATE", "E1A_CTL_H2_PARENT_TRANSITION"):
            if measurements[item].get("control_complete") is not True:
                raise InvalidEvidence("control_observation_incomplete", assertion=item)
        ctl_h1 = measurements["E1A_CTL_H1_UNRELATED_UPDATE"]
        if (
            type(ctl_h1.get("updates")) is not int
            or type(ctl_h1.get("expected_updates")) is not int
            or ctl_h1.get("expected_updates") != 10
            or any(
                not isinstance(ctl_h1.get(key), str) or not ctl_h1[key].strip()
                for key in ("route_id", "ad_id", "view_id", "observer_id")
            )
        ):
            raise InvalidEvidence("h1_control_criterion_failed")
        ctl_h2 = measurements["E1A_CTL_H2_PARENT_TRANSITION"]
        if type(ctl_h2.get("expected_parent_change")) is not bool:
            raise InvalidEvidence("h2_control_expectation_invalid")
        if ctl_h2.get("host_events") != measurements["E1A_H2_HOST_LIFETIME"].get("host_events"):
            raise InvalidEvidence("h2_control_trace_mismatch")
        h2_events = ctl_h2["host_events"]
        stable_parent = (
            len({event["parent_owner"] for event in h2_events}) == 1
            and len({event["parent_id"] for event in h2_events}) == 1
        )
        h1_obs = measurements["E1A_H1_LISTENER_DELTA"]
        h1_counts = [
            (c["global_layout_listener_count"], c["scroll_listener_count"])
            for c in h1_obs["checkpoints"]
        ]
        h1_identity_changed = (
            len(
                {
                    (c["route_id"], c["ad_id"], c["view_id"], c["observer_id"])
                    for c in h1_obs["checkpoints"]
                }
            )
            > 1
        )
        h1_decreased = any(
            new < old for a, b in zip(h1_counts, h1_counts[1:]) for old, new in zip(a, b)
        )
        lifecycle_series = [c["lifecycle_counts"] for c in h1_obs["checkpoints"]]
        lifecycle_decreased = any(
            newer[field] < older[field]
            for older, newer in zip(lifecycle_series, lifecycle_series[1:])
            for field in ("bind", "create", "attach", "detach", "release")
        )
        lifecycle_impossible = any(
            max(series[field] for series in lifecycle_series) == 0
            for field in ("bind", "create", "attach")
        ) or any(
            series["detach"] > series["attach"] or series["release"] > series["attach"]
            for series in lifecycle_series
        )
        ctl_identity = ctl_h1
        positive_identity = h1_obs["checkpoints"][0]
        h1_control_identity_mismatch = any(
            ctl_identity[field] != positive_identity[field]
            for field in ("route_id", "ad_id", "view_id", "observer_id")
        )
        control_parent_changed = (
            len({event["parent_owner"] for event in h2_events}) > 1
            or len({event["parent_id"] for event in h2_events}) > 1
        )
        expected_assertions = {
            "E1A_H1_LISTENER_DELTA": "failed"
            if h1_identity_changed
            else "inconclusive"
            if h1_decreased or lifecycle_decreased or lifecycle_impossible
            else "passed",
            "E1A_CTL_H1_UNRELATED_UPDATE": "passed"
            if ctl_h1.get("updates") == ctl_h1.get("expected_updates") == 10
            and not h1_control_identity_mismatch
            else "failed",
            "E1A_H2_HOST_LIFETIME": "passed",
            "E1A_H3_CALLBACK_BOUNDARY": "passed",
            "E1A_CTL_H2_PARENT_TRANSITION": "passed"
            if control_parent_changed == ctl_h2["expected_parent_change"]
            else "failed",
            "E1A_CTL_H3_BANDWIDTH_ONLY": "passed"
            if bandwidth.get("filter_result") == "ignored"
            and bandwidth.get("downstream_emission") == "none"
            and bandwidth.get("visible_state") == "unchanged"
            else "failed",
            "E1A_CTL_H3_GENUINE_CHANGE": "passed"
            if genuine.get("filter_result") == "accepted"
            and genuine.get("downstream_emission") == "emitted"
            and genuine.get("visible_state") == "updated"
            else "failed",
        }
        for item, expected_status in expected_assertions.items():
            if resolved[("assert", item)] != expected_status:
                raise InvalidEvidence("control_verdict_disagrees_with_measurement", assertion=item)
        if derived != expected_results:
            raise InvalidEvidence("hypothesis_result_mismatch", derived=expected_results)

        statuses = {item: resolved[("assert", item)] for item in EXPECTED}
        if mode == "measurement" and manifest.get("mode") != "measurement":
            raise InvalidEvidence("manifest_mode_mismatch")
        if mode == "measurement" and manifest.get("fault") is not None:
            raise InvalidEvidence("qualification_fault_in_measurement_mode")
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
            if manifest.get("mode") != "negative-control":
                raise InvalidEvidence("manifest_mode_mismatch")
            control = measurements[token]
            fault = manifest.get("fault")
            if not isinstance(fault, dict) or set(fault) != {
                "token",
                "purpose",
                "stimulus_sha256",
                "expected_updates",
                "actual_updates",
            }:
                raise InvalidEvidence("fault_manifest_invalid")
            if (
                fault.get("token") != token
                or fault.get("purpose") != "qualification_deliberate_assertion_failure"
                or fault.get("expected_updates") != 10
                or fault.get("actual_updates") != 11
                or not HEX256.fullmatch(str(fault.get("stimulus_sha256", "")))
            ):
                raise InvalidEvidence("negative_control_input_unbound")
            stimulus = control.get("stimulus")
            if not isinstance(stimulus, str) or hashlib.sha256(
                stimulus.encode("utf-8")
            ).hexdigest() != fault.get("stimulus_sha256"):
                raise InvalidEvidence("negative_control_stimulus_bytes_mismatch")
            try:
                stimulus_data = json.loads(stimulus)
            except (TypeError, json.JSONDecodeError) as exc:
                raise InvalidEvidence("negative_control_stimulus_invalid") from exc
            updates = stimulus_data.get("updates") if isinstance(stimulus_data, dict) else None
            if (
                not isinstance(stimulus_data, dict)
                or set(stimulus_data) != {"purpose", "token", "updates"}
                or stimulus_data.get("purpose") != "qualification_deliberate_assertion_failure"
                or stimulus_data.get("token") != token
                or not isinstance(updates, list)
                or len(updates) != 11
                or updates != list(range(11))
            ):
                raise InvalidEvidence("negative_control_stimulus_invalid")
            diagnostics = [
                row.get("diagnostic")
                for row in pairs[("assert", token)]
                if isinstance(row.get("diagnostic"), str) and row["diagnostic"].strip()
            ]
            if (
                token != "E1A_CTL_H1_UNRELATED_UPDATE"
                or control.get("updates") != len(updates)
                or control.get("expected_updates") != 10
                or control.get("stimulus_sha256") != fault["stimulus_sha256"]
                or failed != [token]
                or any(status != "passed" for item, status in statuses.items() if item != token)
            ):
                raise InvalidEvidence(
                    "negative_control_fault_not_reproduced",
                    statuses=statuses,
                    failed_assertions=failed,
                    native_diagnostics=diagnostics,
                )
            return (
                "failed",
                1,
                {
                    "reason": "intended_negative_control",
                    "native_diagnostics": diagnostics,
                    "native_failure_rows": pairs[("assert", token)],
                    "fault_sha256": fault["stimulus_sha256"],
                    "attempts": sorted(attempts),
                    "failed": token,
                },
            )
        if failed:
            failure_rows = [
                row
                for item in failed
                for row in pairs[("assert", item)]
                if row.get("status") == "failed"
            ]
            return (
                "failed",
                1,
                {
                    "reason": "complete_observation_assertion_failed",
                    "failed_assertions": failed,
                    "native_failure_rows": failure_rows,
                    "attempts": sorted(attempts),
                    "hypothesis_results": expected_results,
                },
            )
        if any(value != "passed" for value in statuses.values()):
            raise InvalidEvidence("assertion_incomplete", statuses=statuses)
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
    parser.add_argument("--expected-fault-sha256")
    parser.add_argument("--expected-comparator-sha256", required=True)
    args = parser.parse_args()
    expected = {key: getattr(args, f"expected_{key}") for key in IDENTITY}
    status, code, details = evaluate(
        args.ledger,
        args.run_outcome,
        args.observation_manifest,
        evidence_root=args.evidence_root,
        expected=expected,
        expected_comparator_sha256=args.expected_comparator_sha256,
        mode=args.expect,
        token=args.token,
    )
    if args.expect == "measurement" and (
        args.token is not None or args.expected_fault_sha256 is not None
    ):
        status, code, details = (
            "inconclusive",
            2,
            {"reason": "qualification_fields_in_measurement_mode"},
        )
    if (
        args.expect == "negative-control"
        and code == 1
        and (
            args.expected_fault_sha256 is None
            or details.get("fault_sha256") != args.expected_fault_sha256
        )
    ):
        status, code, details = (
            "inconclusive",
            2,
            {
                **details,
                "reason": "external_fault_digest_missing_or_mismatch",
                "qualification_error": "external_fault_digest_missing_or_mismatch",
            },
        )
    print(json.dumps({"native_status": status, **details}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
