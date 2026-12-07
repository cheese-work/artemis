"""Hermetic inspection access for an occupied quarantine lease."""

from concurrent.futures import ThreadPoolExecutor
import json
import io
from contextlib import redirect_stdout
import sqlite3
import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
import test_device_lease_broker as fixtures
import daemon
from broker import Refused
from daemon import BrokerServer, ControlServer, process_identity
from managed_runs import ManagedRuns as ActualManagedRuns


class StubManagedRuns:
    def resolve(self, binding_id, *, principal, agent_id, issue_id, run_id):
        if binding_id != "binding-1":
            raise ValueError("unknown run")
        return {
            "mode": "managed",
            "binding_id": binding_id,
            "principal": principal,
            "agent_id": agent_id,
            "issue_id": issue_id,
            "run_id": run_id,
        }

    def alive(self, binding):
        return binding.get("run_id") != "dead-run"


class RecoveryAccessTests(unittest.TestCase):
    setUp = fixtures.BrokerTests.setUp
    new_broker = fixtures.BrokerTests.new_broker
    take = fixtures.BrokerTests.take
    refused = fixtures.BrokerTests.refused

    def quarantine(self, device="a"):
        group = self.take(device_id=device)
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='quarantine' WHERE lease_id=?", (group["lease_id"],)
            )
        return group

    def grant(self, group, broker=None, **changes):
        request = {
            "lease_id": group["lease_id"],
            "device_id": "a",
            "leader": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
            "principal": "inspector",
            "agent_id": "inspector-agent",
            "issue_id": "CHE-inspection",
            "run_id": "inspect-run",
            "binding": {"mode": "managed", "binding_id": "binding-1"},
            "purpose": "inspect",
            "ttl": 300,
            "window_ref": "window-1",
        }
        request.update(changes)
        target = broker or self.broker
        target.managed_runs = target.managed_runs or StubManagedRuns()
        return target.grant_recovery_access(**request)

    def test_grant_is_audited_and_preserves_quarantine_and_claim_rows(self):
        group = self.quarantine()
        before = (
            sqlite3.connect(self.path)
            .execute(
                "SELECT state,expires_at,recovery_owner,ops_issue FROM broker_groups WHERE lease_id=?",
                (group["lease_id"],),
            )
            .fetchone()
        )
        access = self.grant(group)
        self.assertEqual(access["purpose"], "inspect")
        self.assertEqual(access["expires_at"], self.now + 300)
        with sqlite3.connect(self.path) as conn:
            after = conn.execute(
                "SELECT state,expires_at,recovery_owner,ops_issue FROM broker_groups WHERE lease_id=?",
                (group["lease_id"],),
            ).fetchone()
            self.assertEqual(
                conn.execute("SELECT count(*) FROM broker_claim_grants").fetchone()[0], 0
            )
            events = [
                json.loads(row[0]) for row in conn.execute("SELECT payload FROM broker_audit")
            ]
        self.assertEqual(after, before)
        grants = [row for row in events if row["event"] == "recovery_access_grant"]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0]["agent"], "inspector-agent")

    def test_exact_retry_returns_same_access_without_extending_or_reauditing(self):
        group = self.quarantine()
        first = self.grant(group)
        self.now += 50
        second = self.grant(group)
        self.assertEqual(second, first)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM broker_audit WHERE payload LIKE '%recovery_access_grant%'"
                ).fetchone()[0],
                1,
            )

    def test_alias_concurrent_grants_have_one_winner(self):
        group = self.quarantine()
        barrier = threading.Barrier(2)

        def attempt(device):
            barrier.wait()
            try:
                return self.grant(group, device_id=device, run_id="run-" + device)
            except Exception as exc:
                return exc

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, ("a", "usb-a")))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        loser = next(result for result in results if not isinstance(result, dict))
        self.assertIsInstance(loser, Refused)
        self.assertEqual(loser.code, "recovery_access_busy")
        with sqlite3.connect(self.path) as conn:
            index = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                ("broker_recovery_access_active_device",),
            ).fetchone()[0]
        self.assertIn("UNIQUE", index.upper())
        self.assertIn("WHERE ended_at IS NULL", index)

    def test_conflicting_duplicate_requests_are_busy_and_leave_one_record(self):
        group = self.quarantine()
        first = self.grant(group)
        for changes in (
            {"run_id": "inspect-run-2"},
            {"issue_id": "CHE-other"},
            {"window_ref": "window-2"},
            {"device_id": "usb-a", "run_id": "inspect-run-3"},
        ):
            with self.subTest(changes=changes):
                self.refused("recovery_access_busy", lambda: self.grant(group, **changes))
        with sqlite3.connect(self.path) as conn:
            rows = conn.execute("SELECT access_id FROM broker_recovery_access").fetchall()
        self.assertEqual(rows, [(first["access_id"],)])

    def assert_ended_access_does_not_block_recovery(self, access, group, reason):
        self.refused(
            "recovery_owner_required",
            lambda: self.broker.recover_quarantine(
                group["lease_id"], recovery_owner="ops-fixture", evidence="receipt"
            ),
        )
        with sqlite3.connect(self.path) as conn:
            ended = conn.execute(
                "SELECT end_reason FROM broker_recovery_access WHERE access_id=?",
                (access["access_id"],),
            ).fetchone()[0]
        self.assertEqual(ended, reason)

    def test_ttl_expired_access_does_not_block_quarantine_recovery_before_maintenance(self):
        group = self.quarantine()
        access = self.grant(group)
        self.now = access["expires_at"] + 10
        self.assert_ended_access_does_not_block_recovery(access, group, "expired")

    def test_dead_run_access_does_not_block_quarantine_recovery_before_maintenance(self):
        group = self.quarantine()
        access = self.grant(group)
        self.broker.managed_runs.alive = lambda binding: False
        self.assert_ended_access_does_not_block_recovery(access, group, "run_ended")

    def test_validation_and_quarantine_are_fail_closed(self):
        group = self.quarantine()
        for changes, code in (
            ({"leader": "wrong"}, "leader_required"),
            ({"purpose": "work"}, "invalid_request"),
            ({"ttl": True}, "invalid_request"),
            ({"ttl": 299}, "invalid_request"),
            ({"ttl": 3601}, "invalid_request"),
            ({"principal": ""}, "invalid_request"),
            ({"agent_id": "5cd75ce5-d323-4004-9779-7e2ccf16bde4"}, "invalid_request"),
            ({"binding": {"mode": "local", "binding_id": "binding-1"}}, "invalid_request"),
            ({"run_id": "dead-run"}, "run_not_live"),
        ):
            with self.subTest(changes=changes):
                self.refused(code, lambda: self.grant(group, **changes))
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM broker_recovery_access").fetchone()[0], 0
            )

    def test_authority_and_quarantine_state_fail_closed(self):
        group = self.quarantine()
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_authority SET generation=2 WHERE singleton=1")
        self.refused("authority_stale", lambda: self.grant(group))
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_authority SET generation=1 WHERE singleton=1")
            conn.execute(
                "UPDATE broker_groups SET state='cleaning' WHERE lease_id=?", (group["lease_id"],)
            )
        self.refused("state_conflict", lambda: self.grant(group))

    def test_active_access_refuses_quarantine_recovery_and_dead_run_expires(self):
        group = self.quarantine()
        access = self.grant(group)
        self.refused(
            "recovery_access_active",
            lambda: self.broker.recover_quarantine(
                group["lease_id"], recovery_owner="ops-fixture", evidence="receipt"
            ),
        )
        self.broker.managed_runs.alive = lambda binding: False
        self.broker.maintain()
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT end_reason FROM broker_recovery_access WHERE access_id=?",
                (access["access_id"],),
            ).fetchone()
        self.assertEqual(row[0], "run_ended")

    def test_restart_preserves_quarantine_and_active_access(self):
        group = self.quarantine()
        access = self.grant(group)
        restarted = self.new_broker(managed_runs=StubManagedRuns())
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM broker_groups WHERE lease_id=?", (group["lease_id"],)
                ).fetchone()[0],
                "quarantine",
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM broker_recovery_access WHERE access_id=? AND ended_at IS NULL",
                    (access["access_id"],),
                ).fetchone()
            )
        self.assertIsNotNone(restarted.inventory())

    def real_managed_binding(self):
        directory = Path(self.temp.name) / "managed-runs"
        directory.mkdir(mode=0o700)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
        )
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        binding_id = "a" * 64
        record = process_identity(child.pid)
        record.pop("mode")
        record.update(
            version=1,
            binding_id=binding_id,
            principal="inspector",
            agent_id="inspector",
            issue_id="CHE-inspection",
            task_id="inspect-run",
            pid_namespace=os.readlink("/proc/self/ns/pid"),
        )
        path = directory / (binding_id + ".json")
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        self.broker.managed_runs = ActualManagedRuns(directory)
        return {"mode": "managed", "binding_id": binding_id}

    def test_real_managed_resolver_binds_fixture_source_to_requested_identity(self):
        group = self.quarantine()
        binding = self.real_managed_binding()
        access = self.grant(
            group, principal="inspector", agent_id="inspector", binding=binding
        )
        self.assertEqual(json.loads(access["binding"])["binding_id"], binding["binding_id"])

    def test_real_managed_resolver_refuses_each_mismatched_identity_field(self):
        group = self.quarantine()
        binding = self.real_managed_binding()
        good = {"principal": "inspector", "agent_id": "inspector", "issue_id": "CHE-inspection"}
        for field, value in (
            ("principal", "other"),
            ("agent_id", "other"),
            ("issue_id", "CHE-other"),
            ("run_id", "other-run"),
        ):
            changes = {**good, "run_id": "inspect-run", field: value}
            with self.subTest(field=field):
                self.refused("run_not_live", lambda: self.grant(group, binding=binding, **changes))
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM broker_recovery_access").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM broker_audit WHERE payload LIKE '%recovery_access_grant%'"
                ).fetchone()[0],
                0,
            )

    def test_audit_flush_failure_commits_no_access(self):
        group = self.quarantine()
        with patch("broker.audit.flush", side_effect=OSError("audit unavailable")):
            with self.assertRaises(OSError):
                self.grant(group)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM broker_recovery_access").fetchone()[0], 0
            )

    def test_revoke_and_expiry_end_access_without_releasing_quarantine(self):
        group = self.quarantine()
        access = self.grant(group)
        result = self.broker.revoke_recovery_access(
            access_id=access["access_id"],
            leader="5cd75ce5-d323-4004-9779-7e2ccf16bde4",
            reason="inspection complete",
        )
        self.assertEqual(result["end_reason"], "revoked")
        self.assertEqual(self.grant(group)["access_id"], access["access_id"])
        self.now += 1
        second = self.grant(group, run_id="inspect-run-2")
        self.now = second["expires_at"]
        self.broker.maintain()
        with sqlite3.connect(self.path) as conn:
            state = conn.execute(
                "SELECT state FROM broker_groups WHERE lease_id=?", (group["lease_id"],)
            ).fetchone()[0]
            reasons = [
                row[0]
                for row in conn.execute(
                    "SELECT end_reason FROM broker_recovery_access ORDER BY granted_at"
                )
            ]
            events = [
                json.loads(row[0])["event"]
                for row in conn.execute("SELECT payload FROM broker_audit")
            ]
        self.assertEqual(state, "quarantine")
        self.assertEqual(reasons, ["revoked", "expired"])
        self.assertEqual(events.count("recovery_access_revoke"), 1)
        self.assertEqual(events.count("recovery_access_expire"), 1)

    def test_foreign_and_restricted_devices_are_refused(self):
        group = self.quarantine()
        self.refused("device_not_on_lease", lambda: self.grant(group, device_id="b"))
        original = self.registry.resolve("a")
        self.registry._aliases["a"] = fixtures.Device(
            "a", ("usb-a",), restricted=True, identity_confirmed=True
        )
        self.refused("device_not_allowed", lambda: self.grant(group))
        self.registry._aliases["a"] = original

    def test_cli_help_exposes_both_control_operations(self):
        output = io.StringIO()
        for operation, expected in (
            ("grant-recovery-access", "--managed-binding"),
            ("revoke-recovery-access", "--access-id"),
        ):
            with self.subTest(operation=operation), redirect_stdout(output):
                with self.assertRaises(SystemExit) as exit_code:
                    daemon.main([operation, "--help"])
                self.assertEqual(exit_code.exception.code, 0)
                self.assertIn(expected, output.getvalue())
            output.seek(0)
            output.truncate(0)

    def test_only_control_socket_accepts_operations_and_inventory_is_active_only(self):
        group = self.quarantine()
        access = self.grant(group)
        holder = BrokerServer.__new__(BrokerServer)
        holder.broker = self.broker
        request = {"op": "grant-recovery-access", "args": {}}
        self.refused("invalid_request", lambda: holder.dispatch(request))
        control = ControlServer.__new__(ControlServer)
        control.broker = self.broker
        result = control.dispatch(
            {
                "op": "revoke-recovery-access",
                "args": {
                    "access_id": access["access_id"],
                    "leader": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                    "reason": "done",
                },
            }
        )
        self.assertEqual(result["end_reason"], "revoked")
        row = next(item for item in self.broker.inventory()["devices"] if item["device_id"] == "a")
        self.assertIsNone(row["recovery_access"])
        self.assertIn("recovery_owner", row["lease"])
        self.assertIn("ops_issue", row["lease"])


if __name__ == "__main__":
    unittest.main()
