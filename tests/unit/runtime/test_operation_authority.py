"""Per-operation `che11395.device_admission.v1` guard: zero ADB after revocation."""

from __future__ import annotations

import asyncio

import pytest

from artemis.runtime import operation_authority as oa
from artemis.runtime.adb_endpoint import AdbEndpoint
from artemis.runtime.endpoint_transport import EndpointTransport

BIND = oa.AdmissionBinding(
    issue_id="issue-1",
    serial="SER1",
    executor_agent_id="agent-1",
    executor_run_id="run-1",
    window_id="win-1",
    lease_id="lease-1",
    admission_root_id="root-1",
)


def good(**over):
    obs = {
        "schema_version": "che11395.device_admission.v1",
        "revision": 1,
        "state": "granted",
        "reply_count": 0,
        "issue_id": "issue-1",
        "canonical_device_id": "SER1",
        "executor_agent_id": "agent-1",
        "executor_run_id": "run-1",
        "window_id": "win-1",
        "lease_id": "lease-1",
        "admission_root_id": "root-1",
        "body_sha256": "a" * 64,
        "not_before": "2027-01-15T07:00:00Z",
        "expires_at": "2027-01-15T09:00:00Z",
        "observed_at_utc": "2027-01-15T08:00:00Z",
    }
    obs.update(over)
    return obs


NOW = oa.parse_utc("2027-01-15T08:00:00Z")


class Clock:
    def __init__(self, wall=NOW, mono=10**12):
        self.wall, self.mono = wall, mono

    def __call__(self):
        return self.wall, self.mono


def guard(source, clock=None, **kw):
    return oa.OperationAuthorityGuard(BIND, source, clock=clock or Clock(), **kw)


def test_granted_observation_passes_and_records_receipt():
    g = guard(lambda: good())
    entry = g.check("preflight")
    assert entry["verified"] is True
    assert entry["operation"] == "preflight"
    assert entry["admission_revision"] == 1 and entry["reply_count"] == 0
    assert entry["admission_body_sha256"] == "a" * 64
    assert g.receipts == [entry]


@pytest.mark.parametrize(
    "over",
    [
        {"state": "revoked"},
        {"revision": 2},
        {"reply_count": 1},
        {"schema_version": "other"},
        {"issue_id": "issue-2"},
        {"canonical_device_id": "SER2"},
        {"executor_agent_id": "agent-2"},
        {"executor_run_id": "run-2"},
        {"window_id": "win-2"},
        {"not_before": "2027-01-15T08:00:01Z"},
        {"expires_at": "2027-01-15T07:59:59Z"},
    ],
)
def test_bad_observation_fails_closed(over):
    g = guard(lambda: good(**over))
    with pytest.raises(oa.OperationAuthorityError):
        g.check("preflight")


def test_deleted_record_or_unavailable_source_is_blocked():
    with pytest.raises(oa.OperationAuthorityError, match="BLOCKED"):
        guard(lambda: None).check("preflight")

    def boom():
        raise OSError("cli down")

    with pytest.raises(oa.OperationAuthorityError, match="BLOCKED"):
        guard(boom).check("preflight")


@pytest.mark.parametrize("delta", [5.01, -0.5])
def test_stale_or_future_observation_fails(delta):
    from datetime import UTC, datetime

    obs = good(observed_at_utc=datetime.fromtimestamp(NOW - delta, UTC).isoformat())
    with pytest.raises(oa.OperationAuthorityError):
        guard(lambda: obs).check("preflight")


def test_backward_monotonic_clock_fails():
    clock = Clock()
    g = guard(lambda: good(), clock)
    g.check("preflight")
    clock.mono -= 1
    with pytest.raises(oa.OperationAuthorityError, match="MONOTONIC"):
        g.check("perfetto_start")


def test_revocation_latches_and_stops_every_later_operation():
    state = {"obs": good()}
    g = guard(lambda: state["obs"])
    g.check("preflight")
    state["obs"] = good(state="revoked")
    with pytest.raises(oa.OperationAuthorityError):
        g.check("perfetto_start")
    state["obs"] = good()  # re-grant must not resurrect the run
    with pytest.raises(oa.OperationAuthorityError, match="LATCHED"):
        g.check("am_start_launch")
    assert [r["verified"] for r in g.receipts] == [True, False, False]


def test_handoff_validator_failure_blocks():
    g = guard(lambda: good(), handoff_validator=lambda: False)
    with pytest.raises(oa.OperationAuthorityError, match="HANDOFF"):
        g.check("preflight")


def test_transport_runs_zero_adb_after_revocation(monkeypatch):
    calls: list[list[str]] = []

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        def run(self, arguments, **kw):
            calls.append(list(arguments))

    monkeypatch.setattr("artemis.runtime.endpoint_transport.AdbSession", FakeSession)
    state = {"obs": good()}
    transport = EndpointTransport(AdbEndpoint.local())
    with oa.installed_guard(guard(lambda: state["obs"])):
        with oa.operation_stage("preflight"):
            transport.run(["devices"])
        state["obs"] = good(state="revoked")
        with pytest.raises(oa.OperationAuthorityError):
            transport.run(["devices"])
        with pytest.raises(oa.OperationAuthorityError):
            transport.popen(["devices"])
        with pytest.raises(oa.OperationAuthorityError):
            asyncio.run(transport.create_subprocess(["devices"]))
    assert calls == [["devices"]]


def test_no_guard_installed_is_a_noop(monkeypatch):
    calls = []

    class FakeSession:
        def __init__(self, *a, **k):
            pass

        def run(self, arguments, **kw):
            calls.append(arguments)

    monkeypatch.setattr("artemis.runtime.endpoint_transport.AdbSession", FakeSession)
    EndpointTransport(AdbEndpoint.local()).run(["devices"])
    assert calls == [["devices"]]


def test_receipts_match_pr365_structured_authority_contract():
    g = guard(lambda: good())
    for stage in (
        "preflight",
        "perfetto_start",
        "am_start_launch",
        "perfetto_stop_pull",
        "device_cleanup",
    ):
        g.check(stage)
    entries = g.structured_authority_checks()
    assert [e["operation"] for e in entries] == [
        "preflight",
        "perfetto_start",
        "am_start_launch",
        "perfetto_stop_pull",
        "device_cleanup",
    ]
    for key in (
        "verified",
        "admission_root_id",
        "admission_body_sha256",
        "admission_revision",
        "admission_state",
        "reply_count",
        "lease_id",
        "lease_state",
        "lease_access_phase",
        "executor_run_id",
        "collection_duration_ms",
        "checked_at_utc",
    ):
        assert key in entries[0]
    assert entries[0]["lease_state"] == "active" and entries[0]["lease_access_phase"] == "work"
