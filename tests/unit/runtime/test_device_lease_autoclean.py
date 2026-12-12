"""D2a grant-time snapshot and rig autoclean scope tests (CHE-12516 / CHE-12410)."""

from dataclasses import asdict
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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import compose
import test_device_lease_broker as fixtures
import test_device_lease_managed_runs as managed_fixture
from broker import Broker, Device, DeviceRegistry, Refused, is_autoclean_scoped, process_identity
from owned_recovery import OwnedRecovery


def _dumpsys_package(
    package,
    *,
    version_code=42,
    first_install="2026-12-10 08:00:00",
    last_update="2026-12-11 09:30:00",
    signatures="PackageSignatures{1a2b3c4d version:3, past signatures:[], signatures:[cafe1234]}",
):
    return (
        "Packages:\n"
        f"  Package [{package}] (deadbeef):\n"
        f"    versionCode={version_code} minSdk=24 targetSdk=35\n"
        f"    firstInstallTime={first_install}\n"
        f"    lastUpdateTime={last_update}\n"
        f"    signatures={signatures}\n"
        "Hidden system packages:\n"
        f"  Package [{package}] (factory):\n"
        "    versionCode=1 minSdk=24 targetSdk=35\n"
    )


def _fake_adb_responder(
    *,
    packages=None,
    dumpsys_packages=None,
    settings=None,
    account_output=None,
    forward_output="\n",
    reverse_output="\n",
):
    packages = ["com.example.app"] if packages is None else packages
    dumpsys_packages = (
        {pkg: _dumpsys_package(pkg) for pkg in packages}
        if dumpsys_packages is None
        else dumpsys_packages
    )
    default_settings = {
        ("global", "airplane_mode_on"): "0",
        ("global", "wifi_on"): "1",
        ("global", "stay_on_while_plugged_in"): "3",
        ("system", "screen_brightness"): "128",
        ("system", "screen_off_timeout"): "60000",
        ("global", "auto_time"): "1",
        ("global", "adb_enabled"): "1",
    }
    if settings is not None:
        default_settings.update(settings)
    if account_output is None:
        account_output = (
            "User UserInfo{0:Owner:c13}:\n"
            "  Accounts: 2\n"
            "    Account {name=secret.user@gmail.com, type=com.google}\n"
            "    Account {name=work@example.com, type=com.example}\n"
        )

    def adb(endpoint, args, timeout):
        if args == ["shell", "pm", "list", "packages", "-3"]:
            return "".join(f"package:{pkg}\n" for pkg in packages)
        if args[:3] == ["shell", "dumpsys", "package"] and len(args) == 4:
            return dumpsys_packages[args[3]]
        if args[:3] == ["shell", "settings", "get"] and len(args) == 5:
            return default_settings[(args[3], args[4])] + "\n"
        if args == ["shell", "dumpsys", "account"]:
            return account_output
        if args == ["forward", "--list"]:
            return forward_output
        if args == ["reverse", "--list"]:
            return reverse_output
        raise AssertionError(f"unexpected adb args: {args}")

    return adb


class AutocleanSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "leases.db"
        self.now = 100_000.0
        self.claim_guard = threading.RLock()
        self.registry = DeviceRegistry(
            [
                Device(
                    "rig-1", ("usb-rig-1",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device(
                    "rig-2", ("usb-rig-2",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device("root-1", pool="root", restricted=False, identity_confirmed=True),
                Device(
                    "restricted-rig",
                    ("usb-restricted",),
                    pool="rig",
                    restricted=True,
                    identity_confirmed=True,
                    restricted_policy="che-2129",
                ),
            ]
        )
        self.recovery = OwnedRecovery(self.path, registry=self.registry)
        self.broker = Broker(
            self.path,
            self.registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            admitted={"rig-1": "usb-rig-1", "rig-2": "usb-rig-2", "root-1": "root-1"},
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            recovery_io=self.recovery,
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
            snapshot_io=self.recovery.snapshot,
        )

    def take(self, **changes):
        request = dict(
            principal="agent",
            run_id="run-1",
            purpose="CHE-fixture",
            pool="rig",
            count=1,
            ttl=300,
            idempotency_key="take-1",
        )
        request.update(changes)
        return self.broker.acquire(**request)

    def snapshots_in_db(self):
        with sqlite3.connect(self.path) as conn:
            rows = conn.execute(
                "SELECT lease_id, device_id, captured_at, snapshot FROM broker_snapshots ORDER BY device_id"
            ).fetchall()
        return [
            {
                "lease_id": r[0],
                "device_id": r[1],
                "captured_at": r[2],
                "snapshot": json.loads(r[3]),
            }
            for r in rows
        ]

    def test_snapshot_stores_packages_settings_account_count_and_forwards(self):
        adb = _fake_adb_responder(
            forward_output="usb-rig-1 tcp:18888 tcp:18888\n",
            reverse_output="usb-rig-1 tcp:9000 tcp:9001\n",
        )
        seen_writer_lock_free = []

        def checked_adb(endpoint, args, timeout):
            with sqlite3.connect(self.path, timeout=0) as conn:
                conn.execute("BEGIN IMMEDIATE")
                seen_writer_lock_free.append(True)
            return adb(endpoint, args, timeout)

        with patch.object(self.recovery, "_adb_endpoint", side_effect=checked_adb):
            group = self.take(device_id="rig-1")
            # Idempotent replay must not re-run snapshot I/O.
            self.assertEqual(self.take(device_id="rig-1"), group)

        self.assertTrue(seen_writer_lock_free)
        rows = self.snapshots_in_db()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lease_id"], group["lease_id"])
        self.assertEqual(rows[0]["device_id"], "rig-1")
        snap = rows[0]["snapshot"]
        self.assertEqual(
            snap["packages"],
            {
                "com.example.app": {
                    "versionCode": 42,
                    "firstInstallTime": "2026-12-10 08:00:00",
                    "lastUpdateTime": "2026-12-11 09:30:00",
                    "signer": "cafe1234",
                }
            },
        )
        self.assertEqual(
            snap["settings"],
            {
                "airplane_mode_on": "0",
                "wifi_on": "1",
                "stay_on_while_plugged_in": "3",
                "screen_brightness": "128",
                "screen_off_timeout": "60000",
                "auto_time": "1",
                "adb_enabled": "1",
            },
        )
        self.assertEqual(snap["account_count"], 2)
        self.assertNotIn("secret.user@gmail.com", json.dumps(snap))
        self.assertNotIn("work@example.com", json.dumps(snap))
        self.assertEqual(
            snap["forwards"],
            {
                "forward": {"tcp:18888": "tcp:18888"},
                "reverse": {"tcp:9000": "tcp:9001"},
            },
        )

    def test_snapshot_failure_or_unparseable_output_never_grants_that_phone(self):
        bad_outputs = {
            "pm_error": {"shell_pm": "Error: package service died\n"},
            "missing_version_code": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    firstInstallTime=2026-12-10 08:00:00\n"
                    "    lastUpdateTime=2026-12-11 09:30:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "missing_first_install": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    versionCode=1 minSdk=24\n"
                    "    lastUpdateTime=2026-12-11 09:30:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "missing_last_update": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    versionCode=1 minSdk=24\n"
                    "    firstInstallTime=2026-12-10 08:00:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "missing_signer": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    versionCode=1 minSdk=24\n"
                    "    firstInstallTime=2026-12-10 08:00:00\n"
                    "    lastUpdateTime=2026-12-11 09:30:00\n"
                    "    signatures=PackageSignatures{1 version:3, past signatures:[], signatures:[]}\n"
                )
            },
            "unparseable_setting": {"setting_wifi": "Failure calling service settings\n"},
            "unparseable_account": {"account": "Can't find service: account\n"},
            "malformed_forward": {"forward": "malformed\n"},
            "adb_timeout": {"raise": subprocess.TimeoutExpired("adb", 5)},
        }

        for label, fault in bad_outputs.items():
            with self.subTest(label=label):
                base_adb = _fake_adb_responder()

                def faulty_adb(endpoint, args, timeout, _fault=fault, _base=base_adb):
                    if endpoint == "usb-rig-1":
                        if "raise" in _fault:
                            raise _fault["raise"]
                        if (
                            args == ["shell", "pm", "list", "packages", "-3"]
                            and "shell_pm" in _fault
                        ):
                            return _fault["shell_pm"]
                        if args[:3] == ["shell", "dumpsys", "package"] and "dumpsys_pkg" in _fault:
                            return _fault["dumpsys_pkg"]
                        if (
                            args == ["shell", "settings", "get", "global", "wifi_on"]
                            and "setting_wifi" in _fault
                        ):
                            return _fault["setting_wifi"]
                        if args == ["shell", "dumpsys", "account"] and "account" in _fault:
                            return _fault["account"]
                        if args == ["forward", "--list"] and "forward" in _fault:
                            return _fault["forward"]
                    return _base(endpoint, args, timeout)

                # Case A: only rig-1 is targeted (rig-2 excluded by device_id); ticket stays queued, no grant.
                with patch.object(self.recovery, "_adb_endpoint", side_effect=faulty_adb):
                    with self.assertRaises(Refused) as caught:
                        self.take(
                            device_id="rig-1",
                            run_id=f"run-only-{label}",
                            issue_id=f"CHE-only-{label}",
                            idempotency_key=f"only-{label}",
                        )
                    self.assertEqual(caught.exception.code, "device_busy")
                    ticket = caught.exception.details["ticket"]
                    self.assertEqual(ticket["state"], "queued")
                    self.assertEqual(ticket["reserved"], [])
                    self.broker.cancel_ticket(
                        ticket_id=ticket["ticket_id"],
                        principal="agent",
                        agent_id="agent",
                        issue_id=ticket["issue_id"],
                    )

                # Case B: pool acquire where rig-1 fails snapshot and rig-2 is free -> rig-2 is granted.
                with patch.object(self.recovery, "_adb_endpoint", side_effect=faulty_adb):
                    got = self.take(
                        run_id=f"run-pool-{label}",
                        issue_id=f"CHE-pool-{label}",
                        idempotency_key=f"pool-{label}",
                    )
                self.assertEqual([d["device_id"] for d in got["devices"]], ["rig-2"])
                self.assertEqual(len(self.snapshots_in_db()), 1)
                with sqlite3.connect(self.path) as conn:
                    conn.execute(
                        "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                        (got["lease_id"],),
                    )
                    conn.execute("DELETE FROM broker_snapshots")

    def test_claim_with_failed_snapshot_does_not_grant_and_offers_next_phone_or_keeps_ticket(self):
        # Hold rig-1 and rig-2, queue a pool ticket, park it, then release both.
        with patch.object(self.recovery, "_adb_endpoint", side_effect=_fake_adb_responder()):
            self.take(run_id="h1", issue_id="CHE-h1", device_id="rig-1", idempotency_key="h1")
            self.take(run_id="h2", issue_id="CHE-h2", device_id="rig-2", idempotency_key="h2")
        with self.assertRaises(Refused) as busy:
            self.take(run_id="wait", issue_id="CHE-wait", idempotency_key="wait")
        ticket = busy.exception.details["ticket"]
        self.broker.park(
            ticket_id=ticket["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait",
            run_id="wait",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_groups SET state='released'")
        offered = self.broker.ticket_status(
            ticket_id=ticket["ticket_id"], principal="agent", agent_id="agent", issue_id="CHE-wait"
        )
        self.assertEqual(offered["state"], "offered")
        offered_dev = offered["reserved"][0]
        other_dev = "rig-2" if offered_dev == "rig-1" else "rig-1"
        offered_ep = self.broker.admitted[offered_dev]
        base_adb = _fake_adb_responder()

        def fail_offered_only(endpoint, args, timeout):
            if endpoint == offered_ep and args == ["shell", "dumpsys", "account"]:
                raise RuntimeError("adb read failed")
            return base_adb(endpoint, args, timeout)

        # Next phone (other_dev) is free -> claim refuses grant for offered_dev and offers other_dev.
        with patch.object(self.recovery, "_adb_endpoint", side_effect=fail_offered_only):
            with self.assertRaises(Refused) as caught:
                self.broker.claim(
                    ticket_id=ticket["ticket_id"],
                    principal="agent",
                    agent_id="agent",
                    issue_id="CHE-wait",
                    run_id="succ-1",
                    binding=process_identity(os.getpid()),
                    idempotency_key="claim-1",
                )
            self.assertEqual(caught.exception.code, "device_busy")
            reoffered = caught.exception.details["ticket"]
            self.assertEqual(reoffered["state"], "offered")
            self.assertEqual(reoffered["reserved"], [other_dev])

        # Single-device ticket for other_dev: snapshot failure leaves ticket queued with no grant.
        self.broker.cancel_ticket(
            ticket_id=ticket["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait",
        )
        with patch.object(self.recovery, "_adb_endpoint", side_effect=base_adb):
            hold_other = self.take(
                run_id="hold-other",
                issue_id="CHE-hold-other",
                device_id=other_dev,
                idempotency_key="hold-other",
            )
        with self.assertRaises(Refused) as busy2:
            self.take(
                run_id="wait-2",
                issue_id="CHE-wait-2",
                device_id=other_dev,
                idempotency_key="wait-2",
            )
        ticket2 = busy2.exception.details["ticket"]
        self.broker.park(
            ticket_id=ticket2["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait-2",
            run_id="wait-2",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                (hold_other["lease_id"],),
            )
        offered2 = self.broker.ticket_status(
            ticket_id=ticket2["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait-2",
        )
        self.assertEqual(offered2["state"], "offered")

        def fail_all(endpoint, args, timeout):
            raise RuntimeError("adb read failed")

        with patch.object(self.recovery, "_adb_endpoint", side_effect=fail_all):
            with self.assertRaises(Refused) as caught:
                self.broker.claim(
                    ticket_id=ticket2["ticket_id"],
                    principal="agent",
                    agent_id="agent",
                    issue_id="CHE-wait-2",
                    run_id="succ-2",
                    binding=process_identity(os.getpid()),
                    idempotency_key="claim-2",
                )
            self.assertEqual(caught.exception.code, "device_busy")
            stayed = caught.exception.details["ticket"]
            self.assertEqual(stayed["state"], "queued")
            self.assertEqual(stayed["reserved"], [])

    def test_scope_rule_excludes_avd_startup_remote_binding_and_restricted_device(self):
        # 1. Remote binding gets no snapshot and is out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for remote")
        ):
            remote_group = self.take(
                device_id="rig-1",
                binding={"mode": "remote"},
                run_id="run-remote",
                issue_id="CHE-remote",
                idempotency_key="remote",
            )
        self.assertEqual(self.snapshots_in_db(), [])
        self.assertFalse(is_autoclean_scoped(remote_group, self.registry))
        with self.assertRaises(Refused) as caught:
            self.broker.recovery(remote_group["lease_id"], "fencing", "cleaning")
        self.assertEqual(caught.exception.code, "state_conflict")

        # Release remote group cleanly to free rig-1 for subsequent checks.
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='verifying' WHERE lease_id=?",
                (remote_group["lease_id"],),
            )
        with self.assertRaises(Refused) as edge_err:
            self.broker.recovery(remote_group["lease_id"], "verifying", "released")
        self.assertEqual(edge_err.exception.code, "invalid_transition")

        # 2. Restricted device cannot be granted over raw_adb, gets no snapshot, and is out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for restricted")
        ):
            with self.assertRaises(Refused) as restricted_err:
                self.take(
                    device_id="restricted-rig",
                    run_id="run-restricted",
                    issue_id="CHE-restricted",
                    idempotency_key="restricted",
                )
            self.assertEqual(restricted_err.exception.code, "impossible_batch")
        self.assertEqual(self.snapshots_in_db(), [])
        restricted_group = {
            "lease_id": "restricted-lease",
            "pool": "rig",
            "startup": None,
            "binding": {"mode": "local"},
            "devices": [{"device_id": "restricted-rig", "restricted": True}],
            "recovery_owner": None,
        }
        self.assertFalse(is_autoclean_scoped(restricted_group, self.registry))

        # 3. Root pool is also out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for root")
        ):
            root_group = self.take(
                pool="root",
                device_id="root-1",
                run_id="run-root",
                issue_id="CHE-root",
                idempotency_key="root",
            )
        self.assertEqual(self.snapshots_in_db(), [])
        self.assertFalse(is_autoclean_scoped(root_group, self.registry))

        # 4. AVD startup group gets no snapshot and no new edge.
        avd_registry = DeviceRegistry.load(ROOT / "tests/fixtures/device_lease/avd.json")
        avd_device = next(d for d in avd_registry.devices() if d.kind == "avd")
        avd_db = Path(self.temp.name) / "avd.db"
        avd_dir = Path(self.temp.name) / "bindings"
        avd_dir.mkdir(mode=0o700)
        from managed_runs import ManagedRuns

        binding_id = "a" * 64
        record = dict(process_identity(os.getpid()))
        record.pop("mode")
        record.update(
            version=1,
            binding_id=binding_id,
            agent_id="agent",
            principal="agent",
            task_id="run-avd",
            issue_id="CHE-avd",
            pid_namespace=os.readlink("/proc/self/ns/pid"),
        )
        record_path = avd_dir / f"{binding_id}.json"
        record_path.write_text(json.dumps(record))
        record_path.chmod(0o600)
        avd_recovery = OwnedRecovery(avd_db, registry=avd_registry)
        proof = {
            "generation": 1,
            "device": json.loads(json.dumps(asdict(avd_device))),
            "principal": "agent",
            "agent_id": "agent",
            "issue_id": "CHE-avd",
            "run_id": "run-avd",
            "grant": {"reference": "g", "observed_at": self.now, "expires_at": self.now + 900},
            "release": {
                "verifier": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                "holder": "prior",
                "evidence": "ev",
                "passed": True,
            },
        }
        avd_broker = Broker(
            avd_db,
            avd_registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            managed_runs=ManagedRuns(avd_dir),
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            startup_snapshot=lambda: proof,
            recovery_io=avd_recovery,
            recovery_owner="ops",
            ops_issue="CHE-ops",
            snapshot_io=avd_recovery.snapshot,
        )
        with patch.object(
            avd_recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for AVD")
        ):
            avd_group = avd_broker.start(
                principal="agent",
                agent_id="agent",
                issue_id="CHE-avd",
                run_id="run-avd",
                purpose="CHE-avd",
                device_id=avd_device.device_id,
                binding={"mode": "managed", "binding_id": binding_id},
                idempotency_key="start-1",
            )
        with sqlite3.connect(avd_db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM broker_snapshots").fetchone()[0], 0)
        self.assertFalse(is_autoclean_scoped(avd_group, avd_registry))
        with sqlite3.connect(avd_db) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='verifying' WHERE lease_id=?",
                (avd_group["lease_id"],),
            )
        with self.assertRaises(Refused) as avd_edge:
            avd_broker.recovery(avd_group["lease_id"], "verifying", "released")
        self.assertEqual(avd_edge.exception.code, "invalid_transition")

    def test_compose_wires_snapshot_io_to_owned_recovery(self):
        root = Path(self.temp.name) / "composed"
        root.mkdir(mode=0o700)
        (root / "locks").mkdir()
        now = time.time()
        admitted_path = root / "admitted.json"
        admitted_path.write_text(
            json.dumps(
                {
                    "generation": 1,
                    "devices": [
                        {
                            "device_id": "rig-1",
                            "endpoint": "usb-rig-1",
                            "state": "device",
                            "observed_at": now,
                            "grant": {
                                "reference": "CHE-fixture",
                                "observed_at": now,
                                "expires_at": now + 300,
                            },
                        }
                    ],
                }
            )
        )
        admitted_path.chmod(0o600)
        cfg_path = root / "composition.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "admitted": {"path": str(admitted_path), "max_age_seconds": 60},
                    "artemis_locks_dir": str(root / "locks"),
                    "android_claims": {"source": "ledger", "max_age_seconds": 60},
                    "guard_path": str(root / "claims.guard"),
                    "recovery": {
                        "adapter": "owned",
                        "owner": "ops-fixture",
                        "ops_issue": "CHE-fixture",
                    },
                    "leader_control_socket": str(root / "leader" / "control.sock"),
                    "leader_id": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                }
            )
        )
        cfg_path.chmod(0o600)
        db_path = root / "leases.sqlite3"
        composed = compose.compose(cfg_path, self.registry, db_path=db_path)
        composed["ledger"].census(
            generation=1,
            observed_at=now,
            complete=True,
            writers=["android", "artemis"],
            claims=[],
        )
        broker = Broker(
            db_path, self.registry, clock=lambda: now, monotonic=lambda: now, **composed["broker"]
        )
        with patch.object(broker.recovery_io, "_adb_endpoint", side_effect=_fake_adb_responder()):
            group = broker.acquire(
                principal="agent",
                run_id="run-composed",
                purpose="CHE-composed",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                idempotency_key="composed-1",
            )
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT device_id, snapshot FROM broker_snapshots WHERE lease_id=?",
                (group["lease_id"],),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "rig-1")
        self.assertEqual(json.loads(rows[0][1])["account_count"], 2)


if __name__ == "__main__":
    unittest.main()
