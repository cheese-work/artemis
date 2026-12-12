"""D4a maintenance barrier and 3db7d90b schema-rule tests. Synthetic devices only."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
from broker import Broker, Device, DeviceRegistry, Refused, process_identity
import compose
from compose import FileGuard
from daemon import BrokerServer, ControlServer
from device_lease.claims import ClaimLedger
from device_lease.transport import rpc
from managed_runs import ManagedRuns
from registry import AdmissionSnapshot


# Exact PRAGMA table_info(table) snapshot of every table in leases.sqlite3 at 3db7d90b.
SCHEMA_AT_3DB7D90B = {
    "android_claim_handoffs": [
        (0, "claim_id", "TEXT", 0, None, 1),
        (1, "lease_id", "TEXT", 1, None, 0),
        (2, "claim", "TEXT", 1, None, 0),
        (3, "consent", "TEXT", 1, None, 0),
        (4, "transferred_at", "REAL", 1, None, 0),
    ],
    "android_claim_lifecycle": [
        (0, "singleton", "INTEGER", 0, None, 1),
        (1, "digest", "TEXT", 1, None, 0),
    ],
    "android_claim_source": [
        (0, "singleton", "INTEGER", 0, None, 1),
        (1, "generation", "INTEGER", 1, None, 0),
        (2, "complete", "INTEGER", 1, None, 0),
        (3, "observed_at", "REAL", 1, None, 0),
        (4, "max_age", "INTEGER", 1, None, 0),
        (5, "aliases", "TEXT", 1, None, 0),
        (6, "guard_path", "TEXT", 1, None, 0),
        (7, "lock_dir", "TEXT", 1, None, 0),
    ],
    "android_claims": [
        (0, "claim_id", "TEXT", 0, None, 1),
        (1, "device_id", "TEXT", 1, None, 0),
        (2, "owner", "TEXT", 1, None, 0),
        (3, "run_id", "TEXT", 1, None, 0),
        (4, "reference", "TEXT", 1, None, 0),
    ],
    "broker_access": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "phase", "TEXT", 1, None, 0),
        (2, "startup", "TEXT", 0, None, 0),
    ],
    "broker_audit": [
        (0, "seq", "INTEGER", 0, None, 1),
        (1, "payload", "TEXT", 1, None, 0),
    ],
    "broker_authority": [
        (0, "singleton", "INTEGER", 0, None, 1),
        (1, "name", "TEXT", 1, None, 0),
        (2, "generation", "INTEGER", 1, None, 0),
        (3, "state", "TEXT", 1, None, 0),
        (4, "fenced", "INTEGER", 1, None, 0),
    ],
    "broker_avd_work": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "grant", "TEXT", 1, None, 0),
        (2, "lock_path", "TEXT", 1, None, 0),
        (3, "owner", "TEXT", 1, None, 0),
        (4, "peer", "TEXT", 1, None, 0),
    ],
    "broker_bindings": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "binding", "TEXT", 1, None, 0),
        (2, "heartbeat_mono", "REAL", 1, None, 0),
        (3, "expiry_mono", "REAL", 1, None, 0),
    ],
    "broker_changes": [
        (0, "seq", "INTEGER", 0, None, 1),
        (1, "lease_id", "TEXT", 1, None, 0),
        (2, "change", "TEXT", 1, None, 0),
    ],
    "broker_claim_grants": [
        (0, "lease_id", "TEXT", 1, None, 1),
        (1, "device_id", "TEXT", 1, None, 2),
        (2, "agent_id", "TEXT", 1, None, 0),
        (3, "issue_id", "TEXT", 1, None, 0),
        (4, "run_id", "TEXT", 1, None, 0),
        (5, "reference", "TEXT", 1, None, 0),
        (6, "granted_at", "REAL", 1, None, 0),
        (7, "expires_at", "REAL", 1, None, 0),
    ],
    "broker_claim_latency": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "offer_sequence", "INTEGER", 1, None, 0),
        (2, "readback_at", "REAL", 1, None, 0),
        (3, "claimed_at", "REAL", 1, None, 0),
        (4, "latency_seconds", "REAL", 1, None, 0),
        (5, "run_id", "TEXT", 1, None, 0),
    ],
    "broker_context": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "agent", "TEXT", 1, None, 0),
        (2, "issue", "TEXT", 1, None, 0),
    ],
    "broker_decisions": [
        (0, "sequence", "INTEGER", 0, None, 1),
        (1, "entry", "TEXT", 1, None, 0),
    ],
    "broker_device_usage": [
        (0, "device_id", "TEXT", 0, None, 1),
        (1, "last_used_at", "REAL", 1, None, 0),
    ],
    "broker_devices": [
        (0, "lease_id", "TEXT", 1, None, 1),
        (1, "device_id", "TEXT", 1, None, 2),
        (2, "endpoint", "TEXT", 1, None, 0),
        (3, "restricted", "INTEGER", 1, None, 0),
        (4, "space_epoch", "INTEGER", 0, None, 0),
    ],
    "broker_groups": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "principal", "TEXT", 1, None, 0),
        (2, "run_id", "TEXT", 1, None, 0),
        (3, "purpose", "TEXT", 1, None, 0),
        (4, "started_at", "REAL", 1, None, 0),
        (5, "expires_at", "REAL", 1, None, 0),
        (6, "ttl", "INTEGER", 1, None, 0),
        (7, "hard_deadline", "REAL", 1, None, 0),
        (8, "state", "TEXT", 1, None, 0),
        (9, "recovery_owner", "TEXT", 0, None, 0),
        (10, "ops_issue", "TEXT", 0, None, 0),
    ],
    "broker_launches": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "generation", "INTEGER", 1, None, 0),
        (2, "grant_ref", "TEXT", 1, None, 0),
        (3, "state", "TEXT", 1, None, 0),
        (4, "journal", "TEXT", 0, None, 0),
        (5, "identity", "TEXT", 0, None, 0),
    ],
    "broker_offer_clock": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "expires_mono", "REAL", 1, None, 0),
    ],
    "broker_parked_runs": [
        (0, "ticket_id", "TEXT", 1, None, 1),
        (1, "run_id", "TEXT", 1, None, 2),
    ],
    "broker_reconcile": [
        (0, "lease_id", "TEXT", 0, None, 1),
    ],
    "broker_recovery_deadlines": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "deadline_mono", "REAL", 1, None, 0),
    ],
    "broker_requests": [
        (0, "principal", "TEXT", 1, None, 1),
        (1, "run_id", "TEXT", 1, None, 2),
        (2, "key", "TEXT", 1, None, 3),
        (3, "fingerprint", "TEXT", 1, None, 0),
        (4, "response", "TEXT", 1, None, 0),
    ],
    "broker_runs": [
        (0, "principal", "TEXT", 1, None, 1),
        (1, "run_id", "TEXT", 1, None, 2),
        (2, "started_at", "REAL", 1, None, 0),
        (3, "hard_deadline", "REAL", 1, None, 0),
    ],
    "broker_startup_tickets": [
        (0, "ticket_id", "TEXT", 0, None, 1),
    ],
    "broker_ticket_filters": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "model", "TEXT", 0, None, 0),
        (2, "api", "INTEGER", 0, None, 0),
    ],
    "broker_ticket_origins": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "run_id", "TEXT", 1, None, 0),
    ],
    "broker_ticket_wait": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "purpose", "TEXT", 1, None, 0),
        (2, "last_activity", "REAL", 1, None, 0),
        (3, "binding", "TEXT", 0, None, 0),
    ],
    "broker_tickets": [
        (0, "ticket_id", "TEXT", 0, None, 1),
        (1, "principal", "TEXT", 1, None, 0),
        (2, "agent_id", "TEXT", 1, None, 0),
        (3, "issue_id", "TEXT", 1, None, 0),
        (4, "pool", "TEXT", 1, None, 0),
        (5, "device_id", "TEXT", 0, None, 0),
        (6, "count", "INTEGER", 1, None, 0),
        (7, "ttl", "INTEGER", 1, None, 0),
        (8, "position", "INTEGER", 1, None, 0),
        (9, "state", "TEXT", 1, None, 0),
        (10, "reserved", "TEXT", 1, "'[]'", 0),
        (11, "offer_sequence", "INTEGER", 1, "0", 0),
        (12, "offer_expires_at", "REAL", 0, None, 0),
        (13, "missed_offers", "INTEGER", 1, "0", 0),
    ],
    "broker_verifications": [
        (0, "lease_id", "TEXT", 0, None, 1),
        (1, "verifier", "TEXT", 1, None, 0),
        (2, "evidence", "TEXT", 1, None, 0),
    ],
}


def assert_3db7d90b_schema_unchanged(conn):
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    for table, expected_cols in SCHEMA_AT_3DB7D90B.items():
        if table not in existing:
            raise AssertionError(f"missing 3db7d90b table: {table}")
        actual_cols = [tuple(row) for row in conn.execute(f"PRAGMA table_info({table})")]
        if actual_cols != expected_cols:
            raise AssertionError(
                f"schema rule violated on {table}: expected {expected_cols}, got {actual_cols}"
            )


class MaintenanceBarrierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "leases.db"
        self.lock_dir = Path(self.temp.name) / "locks"
        self.lock_dir.mkdir(mode=0o700)
        self.now = 100_000.0
        self.claim_guard = threading.RLock()
        self.registry = DeviceRegistry(
            [
                Device("a", ("usb-a",), restricted=False, identity_confirmed=True),
                Device("b", ("usb-b",), restricted=False, identity_confirmed=True),
            ]
        )
        self.broker = self.new_broker()

    def new_broker(self, **kwargs):
        defaults = dict(
            clock=lambda: self.now,
            monotonic=time.monotonic,
            admitted={"a": "usb-a", "b": "usb-b"},
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
        )
        defaults.update(kwargs)
        broker = Broker(self.path, self.registry, **defaults)
        broker.admission_sources = {"artemis": lambda: [], "android": lambda: []}
        broker.admission_guard = lambda: self.claim_guard
        return broker

    def take(self, broker=None, **changes):
        request = dict(
            principal="agent",
            run_id="run-1",
            purpose="CHE-fixture",
            pool="rig",
            count=1,
            ttl=300,
            idempotency_key="take-1",
            binding={"mode": "remote"},
        )
        request.update(changes)
        return (broker or self.broker).acquire(**request)

    def refused(self, code, operation):
        with self.assertRaises(Refused) as caught:
            operation()
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_acquire_offers_and_claims_refused_during_barrier_and_tickets_keep_waiting(self):
        holder = self.take(device_id="a")
        # Queue a waiting ticket while device a is busy, and park it so it gets offered after release.
        self.refused(
            "device_busy",
            lambda: self.take(
                run_id="waiter-1",
                agent_id="waiter",
                issue_id="CHE-wait-1",
                device_id="a",
                idempotency_key="wait-1",
            ),
        )
        queued_ticket = self.broker.ticket_status(
            ticket_id=self._ticket_id("CHE-wait-1"),
            principal="agent",
            agent_id="waiter",
            issue_id="CHE-wait-1",
        )
        self.broker.park(
            ticket_id=queued_ticket["ticket_id"],
            principal="agent",
            agent_id="waiter",
            issue_id="CHE-wait-1",
            run_id="waiter-1",
        )
        # Release and verify holder so device a offers to queued_ticket, while holding a second queued ticket on b.
        self.broker.release(lease_id=holder["lease_id"], principal="agent", run_id="run-1")
        self.broker.recovery(holder["lease_id"], "fencing", "cleaning")
        self.broker.recovery(holder["lease_id"], "cleaning", "verifying")
        self.broker.verify_release(
            holder["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
        )
        offered = self.broker.ticket_status(
            ticket_id=queued_ticket["ticket_id"],
            principal="agent",
            agent_id="waiter",
            issue_id="CHE-wait-1",
        )
        self.assertEqual(offered["state"], "offered")

        # Hold device b busy in fencing -> queue waiter-2 on b -> begin maintenance in background
        # -> drain b while barrier is active (waiter-2 must stay queued, not offered, until end).
        holder_b = self.take(
            device_id="b", run_id="holder-b", purpose="CHE-b", idempotency_key="take-b"
        )
        self.refused(
            "device_busy",
            lambda: self.take(
                run_id="waiter-2",
                agent_id="waiter2",
                issue_id="CHE-wait-2",
                device_id="b",
                idempotency_key="wait-2",
            ),
        )
        waiter2_id = self._ticket_id("CHE-wait-2")
        self.broker.release(lease_id=holder_b["lease_id"], principal="agent", run_id="holder-b")
        begin_outcome = {}
        begin_done = threading.Event()

        def run_begin():
            try:
                begin_outcome["result"] = self.broker.maintenance(
                    action="begin", timeout=2.0, reason="D4a test", owner="test-owner-1"
                )
            except BaseException as exc:
                begin_outcome["error"] = exc
            finally:
                begin_done.set()

        worker = threading.Thread(target=run_begin)
        worker.start()
        try:
            self.assertFalse(begin_done.wait(0.08))
            self.broker.recovery(holder_b["lease_id"], "fencing", "cleaning")
            self.broker.recovery(holder_b["lease_id"], "cleaning", "verifying")
            self.broker.verify_release(
                holder_b["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
            )
            self.assertTrue(begin_done.wait(2.0))
        finally:
            worker.join(timeout=2.0)
        self.assertNotIn("error", begin_outcome)
        self.assertTrue(begin_outcome["result"]["active"])
        barrier_owner = begin_outcome["result"]["owner"]

        # Acquire during barrier is refused with maintenance and creates no ticket/grant.
        self.refused(
            "maintenance",
            lambda: self.take(
                run_id="new-run",
                agent_id="new",
                issue_id="CHE-new",
                device_id="a",
                idempotency_key="new-acquire",
            ),
        )
        self.assertIsNone(self._ticket_id("CHE-new", allow_missing=True))

        # Claims and offer-window starts are refused with maintenance; pending_offers is empty.
        self.refused(
            "maintenance",
            lambda: self.broker.claim(
                ticket_id=offered["ticket_id"],
                principal="agent",
                agent_id="waiter",
                issue_id="CHE-wait-1",
                run_id="successor-1",
                binding={"mode": "remote"},
                idempotency_key="claim-1",
            ),
        )
        self.refused(
            "maintenance",
            lambda: self.broker.start_offer_window(offered["ticket_id"], offered["offer_sequence"]),
        )
        self.assertEqual(self.broker.pending_offers(), [])
        # Tickets keep waiting (offered stays offered, queued stays queued).
        self.assertEqual(
            self.broker.ticket_status(
                ticket_id=offered["ticket_id"],
                principal="agent",
                agent_id="waiter",
                issue_id="CHE-wait-1",
            )["state"],
            "offered",
        )
        self.assertEqual(
            self.broker.ticket_status(
                ticket_id=waiter2_id,
                principal="agent",
                agent_id="waiter2",
                issue_id="CHE-wait-2",
            )["state"],
            "queued",
        )

        # End maintenance -> queued ticket gets offered and offered ticket can be claimed.
        ended = self.broker.maintenance(action="end", owner=barrier_owner)
        self.assertFalse(ended["active"])
        self.assertEqual(
            self.broker.ticket_status(
                ticket_id=waiter2_id,
                principal="agent",
                agent_id="waiter2",
                issue_id="CHE-wait-2",
            )["state"],
            "offered",
        )
        claimed = self.broker.claim(
            ticket_id=offered["ticket_id"],
            principal="agent",
            agent_id="waiter",
            issue_id="CHE-wait-1",
            run_id="successor-1",
            binding={"mode": "remote"},
            idempotency_key="claim-1",
        )
        self.assertEqual(claimed["state"], "active")

    def _ticket_id(self, issue_id, *, allow_missing=False):
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT ticket_id FROM broker_tickets WHERE issue_id=?", (issue_id,)
            ).fetchone()
        if row is None:
            if allow_missing:
                return None
            raise AssertionError(f"missing ticket for {issue_id}")
        return row[0]

    def test_begin_waits_while_group_is_fencing_or_verifying(self):
        for wait_state in ("fencing", "verifying"):
            with self.subTest(wait_state=wait_state):
                temp_path = Path(self.temp.name) / f"wait-{wait_state}.db"
                broker = Broker(
                    temp_path,
                    self.registry,
                    clock=lambda: self.now,
                    monotonic=time.monotonic,
                    admitted={"a": "usb-a", "b": "usb-b"},
                    recovery_owner="ops-fixture",
                    ops_issue="CHE-fixture",
                )
                broker.admission_sources = {"artemis": lambda: [], "android": lambda: []}
                broker.admission_guard = lambda: self.claim_guard

                group = self.take(broker, device_id="a", idempotency_key=f"take-{wait_state}")
                broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
                if wait_state == "verifying":
                    broker.recovery(group["lease_id"], "fencing", "cleaning")
                    broker.recovery(group["lease_id"], "cleaning", "verifying")

                outcome = {}
                done = threading.Event()

                def call_begin():
                    try:
                        outcome["result"] = broker.maintenance(
                            action="begin", timeout=2.0, owner=f"wait-owner-{wait_state}"
                        )
                    except BaseException as exc:
                        outcome["error"] = exc
                    finally:
                        done.set()

                worker = threading.Thread(target=call_begin)
                worker.start()
                try:
                    # Wait briefly so begin enters its drain loop; it must not finish yet.
                    self.assertFalse(done.wait(0.1), f"begin returned while group in {wait_state}")
                    # While waiting, new acquires are refused with maintenance.
                    self.refused(
                        "maintenance",
                        lambda: self.take(
                            broker,
                            device_id="b",
                            run_id="rival",
                            idempotency_key="rival",
                        ),
                    )
                    if wait_state == "fencing":
                        broker.recovery(group["lease_id"], "fencing", "cleaning")
                        broker.recovery(group["lease_id"], "cleaning", "verifying")
                    broker.verify_release(
                        group["lease_id"],
                        verifier=broker.leader_id,
                        evidence="clean",
                        passed=True,
                    )
                    self.assertTrue(done.wait(2.0), "begin did not complete after drain")
                finally:
                    worker.join(timeout=2.0)

                self.assertNotIn("error", outcome)
                self.assertTrue(outcome["result"]["active"])

    def test_begin_times_out_without_effect(self):
        for stuck_state in ("fencing", "verifying"):
            with self.subTest(stuck_state=stuck_state):
                temp_path = Path(self.temp.name) / f"timeout-{stuck_state}.db"
                broker = Broker(
                    temp_path,
                    self.registry,
                    clock=lambda: self.now,
                    monotonic=time.monotonic,
                    admitted={"a": "usb-a", "b": "usb-b"},
                    recovery_owner="ops-fixture",
                    ops_issue="CHE-fixture",
                )
                broker.admission_sources = {"artemis": lambda: [], "android": lambda: []}
                broker.admission_guard = lambda: self.claim_guard

                group = self.take(broker, device_id="a", idempotency_key=f"take-{stuck_state}")
                broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
                if stuck_state == "verifying":
                    broker.recovery(group["lease_id"], "fencing", "cleaning")
                    broker.recovery(group["lease_id"], "cleaning", "verifying")

                self.refused(
                    "maintenance_timeout",
                    lambda: broker.maintenance(
                        action="begin", timeout=0.05, owner=f"timeout-{stuck_state}"
                    ),
                )
                self.assertFalse(broker.maintenance(action="status")["active"])
                # Subsequent acquire on free device b must succeed because timeout had no effect.
                got_b = self.take(
                    broker, device_id="b", run_id="after-timeout", idempotency_key="after-timeout"
                )
                self.assertEqual(got_b["state"], "active")

    def test_barrier_survives_broker_restart_and_is_control_only(self):
        state = Path(self.temp.name) / "state"
        ctrl_dir = Path(self.temp.name) / "ctrl"
        ctrl_sock = ctrl_dir / "control.sock"

        server1 = BrokerServer(state, self.broker)
        ctrl1 = ControlServer(ctrl_sock, self.broker)
        t_b1 = threading.Thread(target=server1.serve_forever, kwargs={"poll_interval": 0.01})
        t_c1 = threading.Thread(target=ctrl1.serve_forever, kwargs={"poll_interval": 0.01})
        t_b1.start()
        t_c1.start()
        try:
            # Holder socket must never expose maintenance.
            holder_resp = rpc(
                state / "broker.sock", {"op": "maintenance", "args": {"action": "begin"}}
            )
            self.assertEqual(holder_resp["code"], "invalid_request")

            # Enable barrier via CLI on control socket.
            done = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "begin",
                    "--timeout",
                    "2",
                    "--reason",
                    "restart-test",
                    "--owner",
                    "restart-owner-1",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            begun_payload = json.loads(done.stdout)
            self.assertTrue(begun_payload["active"])
            barrier_owner = begun_payload["owner"]
        finally:
            ctrl1.shutdown()
            server1.shutdown()
            t_c1.join(timeout=5)
            t_b1.join(timeout=5)
            ctrl1.server_close()
            server1.server_close()

        # Restart broker and control servers on the same DB.
        restarted_broker = self.new_broker()
        server2 = BrokerServer(state, restarted_broker)
        ctrl2 = ControlServer(ctrl_sock, restarted_broker)
        t_b2 = threading.Thread(target=server2.serve_forever, kwargs={"poll_interval": 0.01})
        t_c2 = threading.Thread(target=ctrl2.serve_forever, kwargs={"poll_interval": 0.01})
        t_b2.start()
        t_c2.start()
        try:
            status = rpc(ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})
            self.assertTrue(status["active"])
            self.assertNotIn("owner", status)
            acq_valid = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state / "broker.sock"),
                    "acquire",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-after-restart",
                    "--purpose",
                    "CHE-fixture",
                    "--ttl",
                    "300",
                    "--idempotency-key",
                    "after-restart",
                    "--pid",
                    str(os.getpid()),
                    "--agent-id",
                    "agent",
                    "--issue-id",
                    "CHE-fixture",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(acq_valid.returncode, 1)
            self.assertEqual(json.loads(acq_valid.stdout)["code"], "maintenance")

            # Wrong-owner or ownerless end after restart is refused; barrier stays active.
            wrong_end = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "end",
                    "--owner",
                    "other-caller",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(wrong_end.returncode, 1)
            self.assertEqual(json.loads(wrong_end.stdout)["code"], "maintenance_not_yours")

            # End maintenance via control CLI with the persisted owner, then acquire succeeds.
            end_done = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "end",
                    "--owner",
                    barrier_owner,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(end_done.returncode, 0, end_done.stderr)
            self.assertFalse(json.loads(end_done.stdout)["active"])
            acq_open = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state / "broker.sock"),
                    "acquire",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-after-end",
                    "--purpose",
                    "CHE-fixture",
                    "--ttl",
                    "300",
                    "--idempotency-key",
                    "after-end",
                    "--pid",
                    str(os.getpid()),
                    "--agent-id",
                    "agent",
                    "--issue-id",
                    "CHE-fixture",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(acq_open.returncode, 0, acq_open.stderr)
            self.assertEqual(json.loads(acq_open.stdout)["state"], "active")
        finally:
            ctrl2.shutdown()
            server2.shutdown()
            t_c2.join(timeout=5)
            t_b2.join(timeout=5)
            ctrl2.server_close()
            server2.server_close()

    def test_schema_rule_preserves_3db7d90b_tables_and_rejects_column_changes(self):
        self.broker.ensure_schema()
        ClaimLedger(self.path, lambda: self.claim_guard, self.registry, self.lock_dir)
        with sqlite3.connect(self.path) as conn:
            assert_3db7d90b_schema_unchanged(conn)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='broker_maintenance'"
                ).fetchone()
            )

        # Prove the schema-rule check catches add, drop, rename, and retype on a 3db7d90b table.
        mutations = {
            "add_column": ["ALTER TABLE broker_groups ADD COLUMN extra TEXT"],
            "drop_column": ["ALTER TABLE broker_groups DROP COLUMN ops_issue"],
            "rename_column": ["ALTER TABLE broker_groups RENAME COLUMN purpose TO label"],
            "retype_column": [
                "CREATE TABLE broker_device_usage_new (device_id TEXT PRIMARY KEY, last_used_at TEXT NOT NULL)",
                "DROP TABLE broker_device_usage",
                "ALTER TABLE broker_device_usage_new RENAME TO broker_device_usage",
            ],
        }
        for kind, statements in mutations.items():
            with self.subTest(kind=kind):
                mutated_db = Path(self.temp.name) / f"mutated-{kind}.db"
                Broker(mutated_db, self.registry).ensure_schema()
                ClaimLedger(mutated_db, lambda: self.claim_guard, self.registry, self.lock_dir)
                with sqlite3.connect(mutated_db) as conn:
                    for stmt in statements:
                        conn.execute(stmt)
                    with self.assertRaises(AssertionError):
                        assert_3db7d90b_schema_unchanged(conn)

    def test_control_server_serves_verify_release_while_maintenance_begin_waits(self):
        state = Path(self.temp.name) / "conc-state"
        ctrl_sock = Path(self.temp.name) / "conc-ctrl/control.sock"
        group = self.take(device_id="a")
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.broker.recovery(group["lease_id"], "fencing", "cleaning")
        self.broker.recovery(group["lease_id"], "cleaning", "verifying")

        server = BrokerServer(state, self.broker)
        ctrl = ControlServer(ctrl_sock, self.broker)
        t_b = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        t_c = threading.Thread(target=ctrl.serve_forever, kwargs={"poll_interval": 0.01})
        t_b.start()
        t_c.start()
        outcome = {}
        done = threading.Event()
        try:

            def call_begin():
                try:
                    outcome["begin"] = rpc(
                        ctrl_sock,
                        {
                            "op": "maintenance",
                            "args": {
                                "action": "begin",
                                "timeout": 3.0,
                                "owner": "conc-owner-1",
                            },
                        },
                    )
                except BaseException as exc:
                    outcome["error"] = exc
                finally:
                    done.set()

            worker = threading.Thread(target=call_begin)
            worker.start()
            self.assertFalse(done.wait(0.1))
            verified = rpc(
                ctrl_sock,
                {
                    "op": "verify-release",
                    "args": {
                        "lease_id": group["lease_id"],
                        "verifier": self.broker.leader_id,
                        "evidence": "clean",
                        "passed": True,
                    },
                },
            )
            self.assertEqual(verified["state"], "released")
            self.assertTrue(done.wait(3.0), "maintenance begin deadlocked ControlServer")
            worker.join(timeout=2.0)
            self.assertNotIn("error", outcome)
            self.assertTrue(outcome["begin"]["active"])
        finally:
            ctrl.shutdown()
            server.shutdown()
            t_c.join(timeout=5)
            t_b.join(timeout=5)
            ctrl.server_close()
            server.server_close()

    def test_concurrent_end_during_begin_wait_interrupts_begin_and_never_returns_active_false(
        self,
    ):
        state = Path(self.temp.name) / "race-state"
        ctrl_sock = Path(self.temp.name) / "race-ctrl/control.sock"
        group = self.take(device_id="a")
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.broker.recovery(group["lease_id"], "fencing", "cleaning")
        self.broker.recovery(group["lease_id"], "cleaning", "verifying")

        server = BrokerServer(state, self.broker)
        ctrl = ControlServer(ctrl_sock, self.broker)
        t_b = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        t_c = threading.Thread(target=ctrl.serve_forever, kwargs={"poll_interval": 0.01})
        t_b.start()
        t_c.start()
        outcome = {}
        done = threading.Event()
        try:

            def call_begin():
                try:
                    outcome["begin"] = rpc(
                        ctrl_sock,
                        {
                            "op": "maintenance",
                            "args": {"action": "begin", "timeout": 3.0, "owner": "caller-1"},
                        },
                    )
                except BaseException as exc:
                    outcome["error"] = exc
                finally:
                    done.set()

            worker = threading.Thread(target=call_begin)
            worker.start()
            # Let begin enter its wait loop: an unowned or other-caller end is refused,
            # while the owning caller ending interrupts begin cleanly.
            self.assertFalse(done.wait(0.1))
            other_end = rpc(
                ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": "caller-2"}}
            )
            self.assertEqual(other_end["code"], "maintenance_not_yours")
            ended = rpc(
                ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": "caller-1"}}
            )
            self.assertFalse(ended["active"])
            # Now drain the verifying group and verify begin fails instead of returning active=False.
            verified = rpc(
                ctrl_sock,
                {
                    "op": "verify-release",
                    "args": {
                        "lease_id": group["lease_id"],
                        "verifier": self.broker.leader_id,
                        "evidence": "clean",
                        "passed": True,
                    },
                },
            )
            self.assertEqual(verified["state"], "released")
            self.assertTrue(done.wait(3.0))
            worker.join(timeout=2.0)
            self.assertNotIn("error", outcome)
            self.assertEqual(outcome["begin"]["code"], "maintenance_interrupted")
            self.assertFalse(
                rpc(ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
            )
        finally:
            ctrl.shutdown()
            server.shutdown()
            t_c.join(timeout=5)
            t_b.join(timeout=5)
            ctrl.server_close()
            server.server_close()

    def test_recover_quarantine_refused_during_maintenance(self):
        state = Path(self.temp.name) / "quar-state"
        ctrl_sock = Path(self.temp.name) / "quar-ctrl/control.sock"
        group = self.take(device_id="a")
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.broker.recovery(
            group["lease_id"],
            "fencing",
            "quarantine",
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
        )

        server = BrokerServer(state, self.broker)
        ctrl = ControlServer(ctrl_sock, self.broker)
        t_b = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        t_c = threading.Thread(target=ctrl.serve_forever, kwargs={"poll_interval": 0.01})
        t_b.start()
        t_c.start()
        try:
            begun = rpc(
                ctrl_sock,
                {
                    "op": "maintenance",
                    "args": {"action": "begin", "timeout": 1.0, "owner": "quar-owner-1"},
                },
            )
            self.assertTrue(begun["active"])

            # Direct call and ControlServer RPC must both refuse recover-quarantine during maintenance.
            self.refused(
                "maintenance",
                lambda: self.broker.recover_quarantine(
                    group["lease_id"], recovery_owner="ops-fixture", evidence="fixed"
                ),
            )
            resp = rpc(
                ctrl_sock,
                {
                    "op": "recover-quarantine",
                    "args": {
                        "lease_id": group["lease_id"],
                        "recovery_owner": "ops-fixture",
                        "evidence": "fixed",
                    },
                },
            )
            self.assertEqual(resp["code"], "maintenance")
            with sqlite3.connect(self.path) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT state FROM broker_groups WHERE lease_id=?", (group["lease_id"],)
                    ).fetchone()[0],
                    "quarantine",
                )

            # Once maintenance ends, recover-quarantine is allowed again.
            ended = rpc(
                ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": begun["owner"]}}
            )
            self.assertFalse(ended["active"])
            recovered = rpc(
                ctrl_sock,
                {
                    "op": "recover-quarantine",
                    "args": {
                        "lease_id": group["lease_id"],
                        "recovery_owner": "ops-fixture",
                        "evidence": "fixed",
                    },
                },
            )
            self.assertEqual(recovered["state"], "verifying")
        finally:
            ctrl.shutdown()
            server.shutdown()
            t_c.join(timeout=5)
            t_b.join(timeout=5)
            ctrl.server_close()
            server.server_close()

    def test_two_callers_cannot_overlap_or_clear_each_others_barrier(self):
        state = Path(self.temp.name) / "two-state"
        ctrl_sock = Path(self.temp.name) / "two-ctrl/control.sock"

        server1 = BrokerServer(state, self.broker)
        ctrl1 = ControlServer(ctrl_sock, self.broker)
        t_b1 = threading.Thread(target=server1.serve_forever, kwargs={"poll_interval": 0.01})
        t_c1 = threading.Thread(target=ctrl1.serve_forever, kwargs={"poll_interval": 0.01})
        t_b1.start()
        t_c1.start()
        try:
            watchdog = rpc(
                ctrl_sock,
                {
                    "op": "maintenance",
                    "args": {"action": "begin", "timeout": 1.0, "owner": "watchdog-tok"},
                },
            )
            self.assertTrue(watchdog["active"])
            watchdog_owner = watchdog["owner"]
            self.assertEqual(watchdog_owner, "watchdog-tok")

            # A second caller cannot begin while watchdog holds the barrier (and failed begin
            # must NOT clear watchdog's barrier).
            switch_try = rpc(
                ctrl_sock,
                {
                    "op": "maintenance",
                    "args": {"action": "begin", "timeout": 0.05, "owner": "switch-tok"},
                },
            )
            self.assertEqual(switch_try["code"], "maintenance_timeout")
            self.assertTrue(
                rpc(ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
            )

            # A second caller cannot end watchdog's barrier without watchdog's owner token.
            for bad_args in ({"action": "end"}, {"action": "end", "owner": "switch-caller"}):
                resp = rpc(ctrl_sock, {"op": "maintenance", "args": bad_args})
                self.assertEqual(resp["code"], "maintenance_not_yours")
            self.assertTrue(
                rpc(ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
            )
        finally:
            ctrl1.shutdown()
            server1.shutdown()
            t_c1.join(timeout=5)
            t_b1.join(timeout=5)
            ctrl1.server_close()
            server1.server_close()

        # After broker restart, exclusivity and holder validation still apply.
        restarted = self.new_broker()
        server2 = BrokerServer(state, restarted)
        ctrl2 = ControlServer(ctrl_sock, restarted)
        t_b2 = threading.Thread(target=server2.serve_forever, kwargs={"poll_interval": 0.01})
        t_c2 = threading.Thread(target=ctrl2.serve_forever, kwargs={"poll_interval": 0.01})
        t_b2.start()
        t_c2.start()
        try:
            switch_after_restart = rpc(
                ctrl_sock,
                {
                    "op": "maintenance",
                    "args": {"action": "begin", "timeout": 0.05, "owner": "switch-tok"},
                },
            )
            self.assertEqual(switch_after_restart["code"], "maintenance_timeout")
            wrong_end = rpc(
                ctrl_sock,
                {"op": "maintenance", "args": {"action": "end", "owner": "switch-caller"}},
            )
            self.assertEqual(wrong_end["code"], "maintenance_not_yours")

            # Watchdog ending its own barrier reopens maintenance for switch.
            ended = rpc(
                ctrl_sock,
                {"op": "maintenance", "args": {"action": "end", "owner": watchdog_owner}},
            )
            self.assertFalse(ended["active"])
            switch_ok = rpc(
                ctrl_sock,
                {
                    "op": "maintenance",
                    "args": {"action": "begin", "timeout": 1.0, "owner": "switch-tok"},
                },
            )
            self.assertTrue(switch_ok["active"])
            self.assertNotEqual(switch_ok["owner"], watchdog_owner)
            switch_end = rpc(
                ctrl_sock,
                {"op": "maintenance", "args": {"action": "end", "owner": switch_ok["owner"]}},
            )
            self.assertFalse(switch_end["active"])
        finally:
            ctrl2.shutdown()
            server2.shutdown()
            t_c2.join(timeout=5)
            t_b2.join(timeout=5)
            ctrl2.server_close()
            server2.server_close()

    def test_begin_requires_caller_owner_token(self):
        self.refused(
            "invalid_request", lambda: self.broker.maintenance(action="begin", timeout=0.1)
        )
        done = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools/device-lease/device-lease"),
                "--control-socket",
                str(Path(self.temp.name) / "unused.sock"),
                "maintenance",
                "begin",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--owner", done.stderr)

    def test_acquire_and_claim_skip_snapshot_io_during_maintenance(self):
        calls = []
        valid_snapshot = {
            "packages": {},
            "settings": {
                "airplane_mode_on": "0",
                "wifi_on": "1",
                "stay_on_while_plugged_in": "0",
                "screen_brightness": "100",
                "screen_off_timeout": "60000",
                "auto_time": "1",
                "adb_enabled": "1",
            },
            "account_count": 0,
            "forwards": {"forward": {}, "reverse": {}},
        }

        def fake_snapshot_io(device_id, endpoint):
            calls.append((device_id, endpoint))
            return valid_snapshot

        broker = self.new_broker(snapshot_io=fake_snapshot_io)
        # Queue and park a ticket while device a is busy so we also exercise claim during maintenance.
        local_binding = process_identity(os.getpid())
        holder = self.take(
            broker=broker, device_id="a", binding=local_binding, idempotency_key="snap-hold"
        )
        self.refused(
            "device_busy",
            lambda: self.take(
                broker=broker,
                run_id="waiter-snap",
                agent_id="waiter",
                issue_id="CHE-wait-snap",
                device_id="a",
                idempotency_key="wait-snap",
                binding=local_binding,
            ),
        )
        wait_ticket_id = self._ticket_id("CHE-wait-snap")
        broker.park(
            ticket_id=wait_ticket_id,
            principal="agent",
            agent_id="waiter",
            issue_id="CHE-wait-snap",
            run_id="waiter-snap",
        )
        broker.release(lease_id=holder["lease_id"], principal="agent", run_id="run-1")
        broker.recovery(holder["lease_id"], "fencing", "cleaning")
        broker.recovery(holder["lease_id"], "cleaning", "verifying")
        broker.verify_release(
            holder["lease_id"], verifier=broker.leader_id, evidence="clean", passed=True
        )
        calls.clear()

        broker.maintenance(action="begin", reason="adb-restart", owner="snap-owner-1")
        self.refused(
            "maintenance",
            lambda: self.take(
                broker=broker,
                run_id="run-during-maint",
                device_id="b",
                idempotency_key="snap-maint-acq",
                binding=local_binding,
            ),
        )
        self.refused(
            "maintenance",
            lambda: broker.claim(
                ticket_id=wait_ticket_id,
                principal="agent",
                agent_id="waiter",
                issue_id="CHE-wait-snap",
                run_id="successor-snap",
                idempotency_key="snap-maint-claim",
                binding=local_binding,
            ),
        )
        self.assertEqual(calls, [])

    def test_transfer_physical_skips_snapshot_io_during_maintenance(self):
        calls = []
        valid_snapshot = {
            "packages": {},
            "settings": {
                "airplane_mode_on": "0",
                "wifi_on": "1",
                "stay_on_while_plugged_in": "0",
                "screen_brightness": "100",
                "screen_off_timeout": "60000",
                "auto_time": "1",
                "adb_enabled": "1",
            },
            "account_count": 0,
            "forwards": {"forward": {}, "reverse": {}},
        }

        def fake_snapshot_io(device_id, endpoint):
            calls.append((device_id, endpoint))
            return valid_snapshot

        bindings_dir = Path(self.temp.name) / "xfer-bindings"
        bindings_dir.mkdir(mode=0o700)
        binding_id = "b" * 64
        record = dict(process_identity(os.getpid()))
        record.pop("mode")
        record.update(
            version=1,
            binding_id=binding_id,
            agent_id="agent",
            principal="agent",
            task_id="run-1",
            issue_id="CHE-fixture",
            pid_namespace=os.readlink("/proc/self/ns/pid"),
        )
        record_path = bindings_dir / f"{binding_id}.json"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        record_path.chmod(0o600)

        locks_dir = Path(self.temp.name) / "xfer-locks"
        locks_dir.mkdir(mode=0o700)
        guard = FileGuard(Path(self.temp.name) / "xfer-claims.guard")
        ledger = ClaimLedger(self.path, guard, self.registry, locks_dir, clock=lambda: self.now)

        broker = self.new_broker(
            snapshot_io=fake_snapshot_io,
            admission_snapshot=lambda: AdmissionSnapshot(
                {"a": "usb-a", "b": "usb-b"},
                {
                    "a": {
                        "reference": "grant-a",
                        "observed_at": self.now,
                        "expires_at": self.now + 900,
                    }
                },
            ),
            managed_runs=ManagedRuns(bindings_dir),
        )
        broker.admission_guard = guard
        broker.admission_sources = {
            "artemis": compose.artemis_locks_reader(locks_dir),
            "android": ledger.read,
        }
        broker.ensure_schema()
        ledger.census(
            generation=7,
            observed_at=self.now,
            complete=True,
            writers=["android", "artemis"],
            claims=[],
        )
        claim_id = ledger.claim("a", owner="agent", run_id="run-1", reference="CHE-fixture")
        ledger.census(
            generation=7,
            observed_at=self.now,
            complete=True,
            writers=["android", "artemis"],
            claims=[
                {
                    "claim_id": claim_id,
                    "device_id": "a",
                    "owner": "agent",
                    "run_id": "run-1",
                    "reference": "CHE-fixture",
                }
            ],
        )
        consent = {
            "claim_id": claim_id,
            "owner": "agent",
            "run_id": "run-1",
            "census_generation": 7,
            "reference": "CHE-fixture",
            "device_id": "a",
            "serial": "usb-a",
            "agent_id": "agent",
            "issue_id": "CHE-fixture",
            "grant_reference": "grant-a",
        }
        binding = {"mode": "managed", "binding_id": binding_id}

        broker.maintenance(action="begin", reason="adb-restart", owner="xfer-owner-1")
        self.refused(
            "maintenance",
            lambda: broker.transfer_physical(
                principal="agent",
                agent_id="agent",
                issue_id="CHE-fixture",
                run_id="run-1",
                device_id="a",
                binding=binding,
                consent=consent,
                actor="operator",
                actor_run_id="operator-run",
                ttl=300,
                idempotency_key="xfer-during-maint",
            ),
        )
        self.assertEqual(calls, [])

        broker.maintenance(action="end", owner="xfer-owner-1")
        transferred = broker.transfer_physical(
            principal="agent",
            agent_id="agent",
            issue_id="CHE-fixture",
            run_id="run-1",
            device_id="a",
            binding=binding,
            consent=consent,
            actor="operator",
            actor_run_id="operator-run",
            ttl=300,
            idempotency_key="xfer-after-maint",
        )
        self.assertEqual(transferred["state"], "active")
        self.assertEqual(calls, [("a", "usb-a")])

    def test_broker_kill_during_drain_wait_and_restart_recovers_with_caller_token(self):
        state_dir = Path(self.temp.name) / "kill-state"
        ctrl_sock = Path(self.temp.name) / "kill-ctrl/control.sock"
        db_path = state_dir / "leases.sqlite3"
        guard_path = Path(self.temp.name) / "claims.guard"
        runner_script = Path(self.temp.name) / "serve_fixture.py"
        runner_script.write_text(
            "\n".join(
                [
                    "import signal, sys, threading",
                    f"sys.path.insert(0, {str(ROOT)!r})",
                    f"sys.path.insert(0, {str(ROOT / 'tools/device-lease')!r})",
                    "from broker import Broker, Device, DeviceRegistry",
                    "from compose import FileGuard",
                    "from daemon import BrokerServer, ControlServer",
                    f"state_dir = {str(state_dir)!r}",
                    f"ctrl_sock = {str(ctrl_sock)!r}",
                    f"db_path = {str(db_path)!r}",
                    f"guard_path = {str(guard_path)!r}",
                    "registry = DeviceRegistry([",
                    "    Device('a', ('usb-a',), restricted=False, identity_confirmed=True),",
                    "    Device('b', ('usb-b',), restricted=False, identity_confirmed=True),",
                    "])",
                    "broker = Broker(",
                    "    db_path,",
                    "    registry,",
                    "    admitted={'a': 'usb-a', 'b': 'usb-b'},",
                    "    admission_sources={'artemis': lambda: [], 'android': lambda: []},",
                    "    admission_guard=FileGuard(guard_path),",
                    "    recovery_owner='ops-fixture',",
                    "    ops_issue='CHE-fixture',",
                    ")",
                    "server = BrokerServer(state_dir, broker)",
                    "ctrl = ControlServer(ctrl_sock, broker)",
                    "t_c = threading.Thread(target=ctrl.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)",
                    "t_c.start()",
                    "signal.signal(signal.SIGTERM, lambda *_: server.shutdown())",
                    "try:",
                    "    server.serve_forever(poll_interval=0.01)",
                    "finally:",
                    "    ctrl.shutdown()",
                    "    t_c.join(timeout=2)",
                    "    ctrl.server_close()",
                    "    server.server_close()",
                ]
            ),
            encoding="utf-8",
        )

        def start_broker_proc():
            proc = subprocess.Popen(
                [sys.executable, str(runner_script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 20.0
            last_exc = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    raise AssertionError(f"broker exited early: {out}\n{err}")
                try:
                    rpc(ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})
                    return proc
                except OSError as exc:
                    last_exc = exc
                    time.sleep(0.02)
            proc.kill()
            out, err = proc.communicate(timeout=5)
            raise AssertionError(
                f"broker control socket never became ready ({last_exc}): out={out!r} err={err!r}"
            )

        proc1 = start_broker_proc()
        begin_proc = None
        proc2 = None
        try:
            acquired = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state_dir / "broker.sock"),
                    "acquire",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-kill-1",
                    "--purpose",
                    "CHE-fixture",
                    "--device-id",
                    "a",
                    "--ttl",
                    "300",
                    "--idempotency-key",
                    "kill-1",
                    "--pid",
                    str(os.getpid()),
                    "--agent-id",
                    "agent",
                    "--issue-id",
                    "CHE-fixture",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(acquired.returncode, 0, acquired.stderr)
            lease_id = json.loads(acquired.stdout)["lease_id"]
            released = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state_dir / "broker.sock"),
                    "release",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-kill-1",
                    "--lease-id",
                    lease_id,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(released.returncode, 0, released.stderr)
            self.assertEqual(json.loads(released.stdout)["state"], "fencing")

            # Start maintenance begin with caller token; it blocks waiting for the fencing group.
            begin_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "begin",
                    "--timeout",
                    "10",
                    "--owner",
                    "caller-tok-1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            wait_deadline = time.monotonic() + 5.0
            persisted = False
            while time.monotonic() < wait_deadline:
                self.assertIsNone(begin_proc.poll(), "begin returned while group still fencing")
                with sqlite3.connect(db_path) as conn:
                    row = conn.execute(
                        "SELECT active, owner FROM broker_maintenance WHERE singleton=1"
                    ).fetchone()
                if row == (1, "caller-tok-1"):
                    persisted = True
                    break
                time.sleep(0.02)
            self.assertTrue(persisted, "maintenance barrier was not persisted during drain wait")

            # Kill the broker process mid-drain so begin never returns to the caller.
            proc1.kill()
            proc1.wait(timeout=5)
            proc1 = None
            begin_proc.wait(timeout=5)
            self.assertNotEqual(begin_proc.returncode, 0)
            begin_proc = None

            # Restart broker process on the same database.
            proc2 = start_broker_proc()

            # 1) Plain begin with a new token is refused until caller-tok-1 ends the barrier.
            new_begin = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "begin",
                    "--timeout",
                    "0.05",
                    "--owner",
                    "caller-tok-2",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(new_begin.returncode, 1)
            self.assertEqual(json.loads(new_begin.stdout)["code"], "maintenance_timeout")

            # 2) end with a wrong token is refused with maintenance_not_yours.
            wrong_end = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "end",
                    "--owner",
                    "wrong-tok",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(wrong_end.returncode, 1)
            self.assertEqual(json.loads(wrong_end.stdout)["code"], "maintenance_not_yours")

            # Grants remain refused while barrier holds.
            acq_blocked = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state_dir / "broker.sock"),
                    "acquire",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-while-held",
                    "--purpose",
                    "CHE-fixture",
                    "--device-id",
                    "b",
                    "--ttl",
                    "300",
                    "--idempotency-key",
                    "held-1",
                    "--pid",
                    str(os.getpid()),
                    "--agent-id",
                    "agent",
                    "--issue-id",
                    "CHE-fixture",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(acq_blocked.returncode, 1)
            self.assertEqual(json.loads(acq_blocked.stdout)["code"], "maintenance")

            # 3) end with caller-tok-1 clears the barrier; once fenced group finishes recovery,
            # grants resume.
            right_end = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(ctrl_sock),
                    "maintenance",
                    "end",
                    "--owner",
                    "caller-tok-1",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(right_end.returncode, 0, right_end.stderr)
            self.assertFalse(json.loads(right_end.stdout)["active"])

            # Finish fencing group recovery (clears broker_reconcile) so grants on a/b can resume.
            rec_broker = Broker(db_path, self.registry, admission_guard=FileGuard(guard_path))
            rec_broker.recovery(lease_id, "fencing", "cleaning")
            rec_broker.recovery(lease_id, "cleaning", "verifying")
            verified = rpc(
                ctrl_sock,
                {
                    "op": "verify-release",
                    "args": {
                        "lease_id": lease_id,
                        "verifier": rec_broker.leader_id,
                        "evidence": "clean",
                        "passed": True,
                    },
                },
            )
            self.assertEqual(verified["state"], "released")

            acq_resumed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--socket",
                    str(state_dir / "broker.sock"),
                    "acquire",
                    "--principal",
                    "agent",
                    "--run-id",
                    "run-resumed",
                    "--purpose",
                    "CHE-fixture",
                    "--device-id",
                    "b",
                    "--ttl",
                    "300",
                    "--idempotency-key",
                    "resumed-1",
                    "--pid",
                    str(os.getpid()),
                    "--agent-id",
                    "agent",
                    "--issue-id",
                    "CHE-fixture",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(acq_resumed.returncode, 0, acq_resumed.stderr)
            self.assertEqual(json.loads(acq_resumed.stdout)["state"], "active")
        finally:
            if begin_proc is not None and begin_proc.poll() is None:
                begin_proc.kill()
                begin_proc.wait(timeout=5)
            for proc in (proc1, proc2):
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
