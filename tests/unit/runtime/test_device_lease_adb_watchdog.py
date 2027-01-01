"""D4b shared-adb systemd service and maintenance-barrier watchdog tests."""

import configparser
import contextlib
import io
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
from broker import Broker, Device, DeviceRegistry, Refused
from compose import FileGuard
from daemon import BrokerServer, ControlServer
from device_lease.transport import rpc


class AdbWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.ctrl_dir = self.root / "ctrl"
        self.ctrl_dir.mkdir(mode=0o700)
        self.ctrl_sock = self.ctrl_dir / "control.sock"
        self.db_path = self.state_dir / "leases.sqlite3"
        self.guard_path = self.state_dir / "claims.guard"
        self.sysfs = self.root / "sys-usb"
        self.sysfs.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.adb_state = self.root / "fake-adb.json"
        self.systemctl_log = self.root / "systemctl.log.jsonl"
        self.fake_adb = self._write_fake_adb()
        self.fake_systemctl = self._write_fake_systemctl()
        self.now = 100_000.0
        self.registry_rows = [
            {
                "device_id": "500c592",
                "aliases": [],
                "pool": "root",
                "model": "Redmi Note 7",
                "api": 34,
                "abi": None,
                "restricted": True,
                "identity_confirmed": False,
                "restricted_policy": None,
            },
            {
                "device_id": "rig-1",
                "aliases": ["usb-rig-1"],
                "pool": "rig",
                "model": "Fixture S9",
                "api": 28,
                "abi": None,
                "restricted": False,
                "identity_confirmed": True,
                "restricted_policy": None,
            },
            {
                "device_id": "rig-2",
                "aliases": [],
                "pool": "rig",
                "model": "Fixture A6",
                "api": 29,
                "abi": None,
                "restricted": False,
                "identity_confirmed": True,
                "restricted_policy": None,
            },
            {
                "device_id": "spare-1",
                "aliases": [],
                "pool": "spare",
                "model": None,
                "api": None,
                "abi": None,
                "restricted": True,
                "identity_confirmed": False,
                "restricted_policy": None,
            },
        ]
        self.registry_path = self.root / "registry.json"
        self.registry_path.write_text(json.dumps(self.registry_rows), encoding="utf-8")
        self.registry = DeviceRegistry.load(self.registry_path)
        self.broker = Broker(
            self.db_path,
            self.registry,
            clock=lambda: self.now,
            monotonic=time.monotonic,
            admitted={"rig-1": "rig-1", "rig-2": "rig-2"},
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=FileGuard(self.guard_path),
        )
        self.server = BrokerServer(self.state_dir, self.broker)
        self.ctrl = ControlServer(self.ctrl_sock, self.broker)
        self.t_server = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        self.t_ctrl = threading.Thread(
            target=self.ctrl.serve_forever, kwargs={"poll_interval": 0.01}
        )
        self.t_server.start()
        self.t_ctrl.start()
        self.addCleanup(self._stop_servers)
        self._set_adb_devices([("rig-1", "device"), ("rig-2", "device")])

    def _stop_servers(self):
        self.ctrl.shutdown()
        self.server.shutdown()
        self.t_ctrl.join(timeout=5)
        self.t_server.join(timeout=5)
        self.ctrl.server_close()
        self.server.server_close()

    def _set_adb_devices(
        self, rows, *, fail_devices=False, pid=4100, next_pid=4200, active_state="active"
    ):
        self.adb_state.write_text(
            json.dumps(
                {
                    "devices": rows,
                    "fail_devices": fail_devices,
                    "pid": pid,
                    "next_pid": next_pid,
                    "active_state": active_state,
                    "restore_on_restart": [("rig-1", "device"), ("rig-2", "device")],
                    "adb_calls": [],
                }
            ),
            encoding="utf-8",
        )

    def _write_fake_adb(self):
        path = self.bin_dir / "fake-adb"
        path.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
state_path = Path({str(self.adb_state)!r})
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("adb_calls", []).append(args)
state_path.write_text(json.dumps(state), encoding="utf-8")
if args[:1] == ["devices"]:
    if state.get("active_state", "active") != "active":
        print("error: adb server down (must not auto-start)", file=sys.stderr)
        sys.exit(99)
    if state.get("fail_devices"):
        print("error: cannot connect to daemon", file=sys.stderr)
        sys.exit(1)
    print("List of devices attached")
    for serial, status in state.get("devices", []):
        print(f"{{serial}}\\t{{status}}")
    sys.exit(0)
sys.exit(2)
""",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _write_fake_systemctl(self):
        path = self.bin_dir / "systemctl"
        path.write_text(
            f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / "tools/device-lease")!r})
from broker import process_identity
from device_lease.transport import rpc

adb_state_path = Path({str(self.adb_state)!r})
log_path = Path({str(self.systemctl_log)!r})
ctrl_sock = Path({str(self.ctrl_sock)!r})
broker_sock = Path({str(self.state_dir / "broker.sock")!r})
args = sys.argv[1:]
if args[:2] == ["--user", "show"]:
    state = json.loads(adb_state_path.read_text(encoding="utf-8"))
    if state.get("show_hang"):
        import time
        time.sleep(float(state["show_hang"]))
    if state.get("show_fail"):
        print("Failed to connect to bus: No such file or directory", file=sys.stderr)
        sys.exit(1)
if args[:2] == ["--user", "show"] and "--property=MainPID" in args:
    state = json.loads(adb_state_path.read_text(encoding="utf-8"))
    print(state.get("pid", 0))
    sys.exit(0)
if args[:2] == ["--user", "show"] and "--property=ActiveState" in args:
    state = json.loads(adb_state_path.read_text(encoding="utf-8"))
    print(state.get("active_state", "active"))
    sys.exit(0)
if args[:2] == ["--user", "restart"]:
    unit = args[2]
    state = json.loads(adb_state_path.read_text(encoding="utf-8"))
    if state.get("fail_restart"):
        state["active_state"] = "failed"
        state["pid"] = 0
        adb_state_path.write_text(json.dumps(state), encoding="utf-8")
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({{"unit": unit, "outcome": "failed"}}) + "\\n")
        sys.exit(1)
    maint = rpc(ctrl_sock, {{"op": "maintenance", "args": {{"action": "status"}}}})
    acq = rpc(broker_sock, {{
        "op": "acquire",
        "args": {{
            "principal": "probe",
            "run_id": "probe-run",
            "purpose": "CHE-probe",
            "pool": "rig",
            "count": 1,
            "ttl": 300,
            "idempotency_key": "probe-1",
            "binding": process_identity(os.getpid()),
        }},
    }})
    old_pid = state.get("pid")
    new_pid = state.get("next_pid", old_pid + 1)
    state["pid"] = new_pid
    state["active_state"] = "active"
    state["fail_devices"] = False
    state["devices"] = state.get("restore_on_restart", state.get("devices", []))
    adb_state_path.write_text(json.dumps(state), encoding="utf-8")
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({{
            "unit": unit,
            "outcome": "restarted",
            "maintenance_active": maint.get("active"),
            "acquire_code": acq.get("code"),
            "old_pid": old_pid,
            "new_pid": new_pid,
        }}) + "\\n")
    sys.exit(0)
sys.exit(2)
""",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _plug_usb(self, serial, *, interface=("ff", "42", "01"), name=None):
        dev = self.sysfs / (name or f"usb-{serial}")
        iface = dev / f"{dev.name}:1.0"
        iface.mkdir(parents=True, exist_ok=True)
        (dev / "serial").write_text(serial + "\n", encoding="utf-8")
        for leaf, val in zip(("Class", "SubClass", "Protocol"), interface):
            (iface / f"bInterface{leaf}").write_text(val + "\n", encoding="utf-8")

    def _unplug_usb(self, serial):
        dev = self.sysfs / f"usb-{serial}"
        if dev.exists():
            for p in sorted(dev.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                else:
                    p.rmdir()
            dev.rmdir()

    def _run_watchdog(self, *, force=False, begin_timeout=0.3):
        import adb_watchdog

        return adb_watchdog.run_watchdog(
            control_socket=self.ctrl_sock,
            registry_path=self.registry_path,
            state_dir=self.state_dir,
            adb_unit="artemis-shared-adb.service",
            adb_bin=str(self.fake_adb),
            systemctl_bin=str(self.fake_systemctl),
            sysfs_root=self.sysfs,
            missing_seconds=120.0,
            retry_seconds=600.0,
            begin_timeout=begin_timeout,
            ready_timeout=2.0,
            force=force,
            clock=lambda: self.now,
        )

    def _systemctl_events(self):
        if not self.systemctl_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.systemctl_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _audit_events(self):
        with sqlite3.connect(self.db_path) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute("SELECT payload FROM broker_audit ORDER BY seq").fetchall()
            ]

    def test_systemd_unit_files_define_shared_adb_and_1min_watchdog(self):
        systemd_dir = ROOT / "tools/device-lease/systemd"
        adb_unit = systemd_dir / "artemis-shared-adb.service"
        wd_unit = systemd_dir / "artemis-shared-adb-watchdog.service"
        wd_timer = systemd_dir / "artemis-shared-adb-watchdog.timer"
        for unit in (adb_unit, wd_unit, wd_timer):
            self.assertTrue(unit.is_file(), f"missing unit file {unit}")

        cp_adb = configparser.ConfigParser(interpolation=None, strict=False)
        cp_adb.read_string(adb_unit.read_text(encoding="utf-8"))
        self.assertEqual(cp_adb["Unit"]["OnFailure"], "artemis-shared-adb-watchdog.service")
        self.assertEqual(cp_adb["Service"]["Type"], "simple")
        self.assertIn("server nodaemon", cp_adb["Service"]["ExecStart"])
        self.assertIn("5037", cp_adb["Service"]["ExecStart"])
        self.assertEqual(cp_adb["Service"]["Restart"], "no")

        cp_timer = configparser.ConfigParser(interpolation=None, strict=False)
        cp_timer.read_string(wd_timer.read_text(encoding="utf-8"))
        self.assertEqual(cp_timer["Timer"]["OnUnitActiveSec"], "60")
        self.assertEqual(cp_timer["Timer"]["Unit"], "artemis-shared-adb-watchdog.service")

        cp_wd = configparser.ConfigParser(interpolation=None, strict=False)
        cp_wd.read_string(wd_unit.read_text(encoding="utf-8"))
        self.assertEqual(cp_wd["Service"]["Type"], "oneshot")
        self.assertIn("adb-watchdog", cp_wd["Service"]["ExecStart"])
        self.assertIn("--adb-unit artemis-shared-adb.service", cp_wd["Service"]["ExecStart"])

    def test_ignores_non_rig_restricted_non_adb_and_under_2min_missing(self):
        # Restricted root/spare and unregistered devices on USB ff/42/01 never trigger restart.
        self._plug_usb("500c592")
        self._plug_usb("spare-1")
        self._plug_usb("unregistered-9")
        # Registered rig-2 with mass-storage USB interface (not ff/42/01) is ignored.
        self._plug_usb("rig-2", interface=("08", "06", "50"))
        # Registered rig-1 is on USB ff/42/01, but present in adb devices (offline/unauthorized count as present).
        self._plug_usb("rig-1")
        self._set_adb_devices([("rig-1", "offline")])
        self._run_watchdog()
        self.now += 300
        res = self._run_watchdog()
        self.assertEqual(res["action"], "noop")
        self.assertEqual(self._systemctl_events(), [])

        # Now rig-1 disappears from adb devices; at +60s and +120s (not > 2 min), still no restart.
        self._set_adb_devices([])
        res0 = self._run_watchdog()
        self.assertEqual(res0["action"], "noop")
        self.now += 60
        res60 = self._run_watchdog()
        self.assertEqual(res60["action"], "noop")
        self.now += 60
        res120 = self._run_watchdog()
        self.assertEqual(res120["action"], "noop")
        self.assertEqual(self._systemctl_events(), [])

        # If rig-1 comes back or is unplugged, timer clears; disappearing again needs > 2 min anew.
        self._unplug_usb("rig-1")
        self._run_watchdog()
        self._plug_usb("rig-1")
        self._run_watchdog()
        self.now += 90
        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.assertEqual(self._systemctl_events(), [])

    def test_restarts_only_after_2min_missing_and_inside_maintenance_barrier(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._set_adb_devices([("rig-2", "device")])  # rig-1 missing from adb devices

        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 121.0
        res = self._run_watchdog()
        self.assertEqual(res["action"], "restarted")
        self.assertEqual(res["exit_code"], 0)

        events = self._systemctl_events()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["maintenance_active"])
        self.assertEqual(events[0]["acquire_code"], "maintenance")
        self.assertEqual(events[0]["old_pid"], 4100)
        self.assertEqual(events[0]["new_pid"], 4200)

        # Barrier is released after restart; acquire succeeds again.
        maint = rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(maint["active"])
        acq = self.broker.acquire(
            principal="agent",
            run_id="after-restart",
            purpose="CHE-test",
            pool="rig",
            device_id="rig-1",
            ttl=300,
            idempotency_key="after-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(acq["state"], "active")

        # Audit log (both SQLite and exported JSONL) records maintenance_begin, shared_adb_restart, and maintenance_end.
        audit_names = [e["event"] for e in self._audit_events()]
        self.assertIn("maintenance_begin", audit_names)
        self.assertIn("shared_adb_restart", audit_names)
        self.assertIn("maintenance_end", audit_names)
        restart_audit = [e for e in self._audit_events() if e["event"] == "shared_adb_restart"][-1]
        self.assertEqual(restart_audit["old_pid"], 4100)
        self.assertEqual(restart_audit["new_pid"], 4200)
        self.assertEqual(restart_audit["device_id"], "rig-1")
        self.assertEqual(restart_audit["outcome"], "restarted")
        jsonl_path = Path(str(self.db_path) + ".audit.jsonl")
        jsonl_events = [
            json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("shared_adb_restart", [e["event"] for e in jsonl_events])

        # Unresponsive adb daemon (`adb devices` failing) while rig phone is on USB > 2 min also restarts.
        self.broker.release(lease_id=acq["lease_id"], principal="agent", run_id="after-restart")
        self.broker.recovery(acq["lease_id"], "fencing", "cleaning")
        self.broker.recovery(acq["lease_id"], "cleaning", "verifying")
        self.broker.verify_release(
            acq["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
        )
        self._set_adb_devices([], fail_devices=True, pid=4200, next_pid=4300)
        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 121.0
        res2 = self._run_watchdog()
        self.assertEqual(res2["action"], "restarted")
        self.assertEqual(res2["old_pid"], 4200)
        self.assertEqual(res2["new_pid"], 4300)

    def test_persistent_missing_phone_restarts_once_until_seen_again(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        healthy = [("rig-2", "device")]
        self._set_adb_devices(healthy)
        state = json.loads(self.adb_state.read_text())
        state["restore_on_restart"] = healthy
        self.adb_state.write_text(json.dumps(state))

        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 180
        result = self._run_watchdog()
        self.assertEqual(result["action"], "restarted")
        self.assertEqual(result["ready_after"], ["rig-2"])
        maint = rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(maint["active"])

        for _ in range(30):
            self.now += 60
            self._run_watchdog()
        self.assertEqual(len(self._systemctl_events()), 1)
        self.assertTrue(self._systemctl_events()[0]["maintenance_active"])
        restart_audits = [e for e in self._audit_events() if e["event"] == "shared_adb_restart"]
        self.assertEqual([e["device_id"] for e in restart_audits], ["rig-1"])

        self._set_adb_devices([("rig-1", "device"), *healthy], pid=4200)
        self.assertEqual(self._run_watchdog()["action"], "noop")
        self._set_adb_devices(healthy, pid=4200, next_pid=4300)
        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 180
        result = self._run_watchdog()
        self.assertEqual(result["action"], "restarted")
        self.assertEqual(result["ready_after"], ["rig-1", "rig-2"])
        self.assertEqual(len(self._systemctl_events()), 2)

    def _assert_server_recovers_with_suppressed_phone(self, active_state):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        healthy = [("rig-2", "device")]
        self._set_adb_devices(healthy)
        state = json.loads(self.adb_state.read_text())
        state["restore_on_restart"] = healthy
        self.adb_state.write_text(json.dumps(state))

        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 180
        self.assertEqual(self._run_watchdog()["action"], "restarted")

        state = json.loads(self.adb_state.read_text())
        state.update(active_state=active_state, pid=0, next_pid=4300)
        self.adb_state.write_text(json.dumps(state))
        if active_state == "inactive":
            self.assertEqual(self._run_watchdog()["action"], "noop")
            self.now += 180
        recovered = self._run_watchdog()

        for _ in range(3):
            self.now += 601
            self._run_watchdog()
        events = self._systemctl_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(recovered["action"], "restarted")
        self.assertEqual(recovered["ready_after"], ["rig-2"])
        self.assertTrue(events[-1]["maintenance_active"])
        self.assertEqual(events[-1]["acquire_code"], "maintenance")
        maint = rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(maint["active"])

    def test_failed_service_recovers_with_suppressed_phone(self):
        self._assert_server_recovers_with_suppressed_phone("failed")

    def test_inactive_service_recovers_with_suppressed_phone(self):
        self._assert_server_recovers_with_suppressed_phone("inactive")

    def test_barrier_timeout_skips_restart_and_retries_in_10_min(self):
        # Active lease prevents maintenance begin from draining within begin_timeout.
        lease = self.broker.acquire(
            principal="holder",
            run_id="busy-run",
            purpose="CHE-busy",
            pool="rig",
            device_id="rig-2",
            ttl=300,
            idempotency_key="busy-1",
            binding={"mode": "remote"},
        )
        self._plug_usb("rig-1")
        self._set_adb_devices([("rig-2", "device")])
        self._run_watchdog()
        self.now += 125.0

        failed = self._run_watchdog(begin_timeout=0.1)
        self.assertEqual(failed["action"], "barrier_failed")
        self.assertEqual(failed["code"], "maintenance_timeout")
        self.assertEqual(failed["exit_code"], 1)
        self.assertEqual(self._systemctl_events(), [])

        # Within 10-min cooldown, watchdog defers without hitting maintenance begin again.
        self.now += 300.0
        deferred = self._run_watchdog(begin_timeout=0.1)
        self.assertEqual(deferred["action"], "deferred")
        self.assertEqual(self._systemctl_events(), [])

        # Release and verify the lease, then advance past 10-min cooldown: retry succeeds.
        self.broker.release(lease_id=lease["lease_id"], principal="holder", run_id="busy-run")
        self.broker.recovery(lease["lease_id"], "fencing", "cleaning")
        self.broker.recovery(lease["lease_id"], "cleaning", "verifying")
        self.broker.verify_release(
            lease["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
        )
        self.now += 305.0
        ok = self._run_watchdog(begin_timeout=0.5)
        self.assertEqual(ok["action"], "restarted")
        self.assertEqual(len(self._systemctl_events()), 1)

    def test_force_flag_and_cli_keeps_barrier_on_failed_restart_and_recovers(self):
        # CLI invocation with --force restarts immediately inside barrier.
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools/device-lease/device-lease"),
                "--control-socket",
                str(self.ctrl_sock),
                "adb-watchdog",
                "--registry",
                str(self.registry_path),
                "--state-dir",
                str(self.state_dir),
                "--adb-unit",
                "artemis-shared-adb.service",
                "--adb-bin",
                str(self.fake_adb),
                "--systemctl-bin",
                str(self.fake_systemctl),
                "--sysfs-root",
                str(self.sysfs),
                "--ready-timeout",
                "2",
                "--force",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["action"], "restarted")
        self.assertEqual(len(self._systemctl_events()), 1)
        self.assertFalse(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )

        # If systemctl restart fails inside the barrier, barrier stays held and acquire is refused.
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state["fail_restart"] = True
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")
        fail_res = self._run_watchdog(force=True)
        self.assertEqual(fail_res["action"], "restart_failed")
        self.assertEqual(fail_res["outcome"], "restart_failed")
        self.assertTrue(fail_res["barrier_held"])
        self.assertEqual(fail_res["exit_code"], 1)
        self.assertTrue(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )
        with self.assertRaises(Refused) as ctx:
            self.broker.acquire(
                principal="agent",
                run_id="while-restart-failed",
                purpose="CHE-test",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                idempotency_key="fail-1",
                binding={"mode": "remote"},
            )
        self.assertEqual(ctx.exception.code, "maintenance")
        restart_audits = [e for e in self._audit_events() if e["event"] == "shared_adb_restart"]
        self.assertEqual(restart_audits[-1]["outcome"], "restart_failed")

        # Within cooldown, non-force tick keeps barrier held without retrying restart.
        self.now += 60.0
        held = self._run_watchdog()
        self.assertEqual(held["action"], "barrier_held")
        self.assertEqual(held["exit_code"], 1)
        self.assertEqual(len(self._systemctl_events()), 2)

        # Once restart succeeds again after cooldown, watchdog retries under held barrier and opens it.
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state["fail_restart"] = False
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")
        self.now += 550.0
        recovered = self._run_watchdog()
        self.assertEqual(recovered["action"], "restarted")
        self.assertEqual(recovered["exit_code"], 0)
        self.assertFalse(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )
        acq = self.broker.acquire(
            principal="agent",
            run_id="after-recovery",
            purpose="CHE-test",
            pool="rig",
            device_id="rig-1",
            ttl=300,
            idempotency_key="rec-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(acq["state"], "active")

    def test_unready_restart_keeps_barrier_until_missing_phones_return(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._set_adb_devices([("rig-1", "device"), ("rig-2", "device")])
        # Simulate restart where previously-ready rig-2 does not come back as device.
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state["restore_on_restart"] = [("rig-1", "device")]
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")

        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["action"], "restart_failed")
        self.assertEqual(unready["outcome"], "restart_unready")
        self.assertTrue(unready["barrier_held"])
        self.assertEqual(unready["exit_code"], 1)
        self.assertTrue(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )
        with self.assertRaises(Refused) as ctx:
            self.broker.acquire(
                principal="agent",
                run_id="while-unready",
                purpose="CHE-test",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                idempotency_key="unready-1",
                binding={"mode": "remote"},
            )
        self.assertEqual(ctx.exception.code, "maintenance")
        restart_audits = [e for e in self._audit_events() if e["event"] == "shared_adb_restart"]
        self.assertEqual(restart_audits[-1]["outcome"], "restart_unready")

        # Next timer tick while rig-2 is still missing holds the barrier without extra restart.
        self.now += 60.0
        still_held = self._run_watchdog()
        self.assertEqual(still_held["action"], "barrier_held")
        self.assertEqual(len(self._systemctl_events()), 1)

        # Once rig-2 returns as device, the next watchdog tick passes checks and ends the barrier.
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state["devices"] = [("rig-1", "device"), ("rig-2", "device")]
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")
        self.now += 60.0
        released = self._run_watchdog()
        self.assertEqual(released["action"], "recovered")
        self.assertEqual(released["exit_code"], 0)
        self.assertEqual(len(self._systemctl_events()), 1)
        self.assertFalse(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )
        acq = self.broker.acquire(
            principal="agent",
            run_id="after-phones-back",
            purpose="CHE-test",
            pool="rig",
            device_id="rig-1",
            ttl=300,
            idempotency_key="back-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(acq["state"], "active")

    def test_failed_service_with_active_group_waits_for_drain_without_unmanaged_adb(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._set_adb_devices([("rig-1", "device"), ("rig-2", "device")])
        self.assertEqual(self._run_watchdog()["action"], "noop")

        # Service crashes while an active group holds rig-2.
        lease = self.broker.acquire(
            principal="holder",
            run_id="active-during-crash",
            purpose="CHE-crash",
            pool="rig",
            device_id="rig-2",
            ttl=300,
            idempotency_key="crash-1",
            binding={"mode": "remote"},
        )
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state["active_state"] = "failed"
        state["pid"] = 0
        state["adb_calls"] = []
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")

        # OnFailure runs adb-watchdog: must NOT invoke `adb devices` while service is failed,
        # and must NOT restart while the active group prevents maintenance begin.
        res = self._run_watchdog(begin_timeout=0.1)
        self.assertEqual(res["action"], "barrier_failed")
        self.assertEqual(res["code"], "maintenance_timeout")
        self.assertEqual(self._systemctl_events(), [])
        adb_calls_while_down = json.loads(self.adb_state.read_text(encoding="utf-8"))["adb_calls"]
        self.assertEqual(adb_calls_while_down, [])

        # Release and verify the active group, advance past cooldown: watchdog recovers inside barrier.
        self.broker.release(
            lease_id=lease["lease_id"], principal="holder", run_id="active-during-crash"
        )
        self.broker.recovery(lease["lease_id"], "fencing", "cleaning")
        self.broker.recovery(lease["lease_id"], "cleaning", "verifying")
        self.broker.verify_release(
            lease["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
        )
        self.now += 601.0
        ok = self._run_watchdog(begin_timeout=0.5)
        self.assertEqual(ok["action"], "restarted")
        self.assertEqual(ok["exit_code"], 0)
        self.assertEqual(len(self._systemctl_events()), 1)
        self.assertTrue(self._systemctl_events()[0]["maintenance_active"])
        self.assertFalse(
            rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]
        )

    def test_record_adb_restart_requires_control_socket_and_active_barrier_owner(self):
        holder_resp = rpc(
            self.state_dir / "broker.sock",
            {
                "op": "record-adb-restart",
                "args": {"owner": "x", "unit": "artemis-shared-adb.service"},
            },
        )
        self.assertEqual(holder_resp["code"], "invalid_request")
        no_barrier = rpc(
            self.ctrl_sock,
            {
                "op": "record-adb-restart",
                "args": {"owner": "x", "unit": "artemis-shared-adb.service", "restart_id": "r-x"},
            },
        )
        self.assertEqual(no_barrier["code"], "maintenance_not_yours")
        missing_id = rpc(
            self.ctrl_sock,
            {
                "op": "record-adb-restart",
                "args": {"owner": "x", "unit": "artemis-shared-adb.service"},
            },
        )
        self.assertEqual(missing_id["code"], "invalid_request")

    # --- CHE-12525 review round 2 (E5 Reviewer, e8440695) regressions ---

    def _update_adb_state(self, **changes):
        state = json.loads(self.adb_state.read_text(encoding="utf-8"))
        state.update(changes)
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")

    def _adb_calls(self):
        return json.loads(self.adb_state.read_text(encoding="utf-8"))["adb_calls"]

    def _maintenance_active(self):
        return rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "status"}})["active"]

    def _assert_acquire_refused_for_maintenance(self, key):
        with self.assertRaises(Refused) as ctx:
            self.broker.acquire(
                principal="agent",
                run_id=f"refused-{key}",
                purpose="CHE-test",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                idempotency_key=key,
                binding={"mode": "remote"},
            )
        self.assertEqual(ctx.exception.code, "maintenance")

    def _restart_audits(self):
        return [e for e in self._audit_events() if e["event"] == "shared_adb_restart"]

    def _rpc_with_faults(self, faults):
        """Wrap the real rpc; faults maps (op, action) to a list of one-shot fault callables."""
        import adb_watchdog

        real_rpc = adb_watchdog.rpc

        def wrapped(sock, request, timeout=None):
            key = (request.get("op"), request.get("args", {}).get("action"))
            queue = faults.get(key)
            if queue:
                return queue.pop(0)(real_rpc, sock, request, timeout)
            return real_rpc(sock, request, timeout=timeout)

        return mock.patch.object(adb_watchdog, "rpc", wrapped)

    @staticmethod
    def _commit_then_raise(exc):
        def fault(real_rpc, sock, request, timeout):
            real_rpc(sock, request, timeout=timeout)
            raise exc

        return fault

    @staticmethod
    def _raise_without_send(exc):
        def fault(real_rpc, sock, request, timeout):
            raise exc

        return fault

    @staticmethod
    def _refuse(code):
        def fault(real_rpc, sock, request, timeout):
            return {"code": code}

        return fault

    def test_failed_systemctl_show_with_server_down_never_invokes_adb_or_begins(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(active_state="failed", pid=0, show_fail=True, adb_calls=[])
        lease = self.broker.acquire(
            principal="holder",
            run_id="active-during-unknown",
            purpose="CHE-unknown",
            pool="rig",
            device_id="rig-2",
            ttl=300,
            idempotency_key="unknown-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(lease["state"], "active")
        for force in (False, True):
            res = self._run_watchdog(force=force)
            self.assertEqual(res["action"], "error")
            self.assertEqual(res["reason"], "unit_state_unknown")
            self.assertEqual(res["exit_code"], 1)
        self.assertEqual(self._adb_calls(), [])
        self.assertEqual(self._systemctl_events(), [])
        self.assertFalse(self._maintenance_active())
        self.assertNotIn("maintenance_begin", [e["event"] for e in self._audit_events()])

    def test_timed_out_systemctl_show_with_server_down_never_invokes_adb(self):
        import adb_watchdog

        self._plug_usb("rig-1")
        self._update_adb_state(active_state="failed", pid=0, show_hang=2.0, adb_calls=[])
        with mock.patch.object(adb_watchdog, "SYSTEMCTL_TIMEOUT", 0.3):
            res = self._run_watchdog(force=True)
        self.assertEqual(res["action"], "error")
        self.assertEqual(res["reason"], "unit_state_unknown")
        self.assertEqual(self._adb_calls(), [])
        self.assertEqual(self._systemctl_events(), [])
        self.assertFalse(self._maintenance_active())

    def test_unknown_systemctl_state_with_held_barrier_never_invokes_adb_or_releases(self):
        import adb_watchdog

        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(restore_on_restart=[("rig-1", "device")])
        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["outcome"], "restart_unready")
        self.assertTrue(self._maintenance_active())

        # Server goes down and systemctl show fails while the watchdog holds the barrier.
        self._update_adb_state(
            active_state="failed",
            pid=0,
            show_fail=True,
            adb_calls=[],
            devices=[("rig-1", "device"), ("rig-2", "device")],
        )
        self.now += 60.0
        held = self._run_watchdog()
        self.assertEqual(held["action"], "barrier_held")
        self.assertTrue(held["barrier_held"])
        self.assertEqual(self._adb_calls(), [])
        self.assertTrue(self._maintenance_active())
        self._assert_acquire_refused_for_maintenance("unknown-held-1")

        # After cooldown the managed restart may run, but readiness cannot pass on unknown state.
        self.now += 600.0
        retried = self._run_watchdog()
        self.assertEqual(retried["action"], "restart_failed")
        self.assertTrue(retried["barrier_held"])
        self.assertEqual(
            [c for c in self._adb_calls() if c[:1] == ["devices"]],
            [],
        )
        self.assertTrue(self._maintenance_active())

        # Timed-out show while held: same result, still no adb.
        self._update_adb_state(show_fail=False, show_hang=2.0, adb_calls=[])
        self.now += 60.0
        with mock.patch.object(adb_watchdog, "SYSTEMCTL_TIMEOUT", 0.3):
            timed_out = self._run_watchdog()
        self.assertEqual(timed_out["action"], "barrier_held")
        self.assertEqual(self._adb_calls(), [])
        self.assertTrue(self._maintenance_active())

        # Once systemctl answers "active" again and phones are ready, recovery releases it.
        self._update_adb_state(
            show_hang=0,
            active_state="active",
            pid=4300,
            devices=[("rig-1", "device"), ("rig-2", "device")],
        )
        self.now += 60.0
        self.assertEqual(self._run_watchdog()["action"], "recovered")
        self.assertFalse(self._maintenance_active())

    def test_lost_restart_audit_response_retries_without_duplicate_and_holds_barrier(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        faults = {("record-adb-restart", None): [self._commit_then_raise(TimeoutError("lost"))]}
        with self._rpc_with_faults(faults):
            res = self._run_watchdog(force=True)
        self.assertEqual(res["action"], "barrier_held")
        self.assertEqual(res["reason"], "audit_pending")
        self.assertEqual(res["exit_code"], 1)
        self.assertTrue(self._maintenance_active())
        self._assert_acquire_refused_for_maintenance("lost-audit-1")
        self.assertEqual(len(self._restart_audits()), 1)
        state = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        self.assertIsNotNone(state["pending_audit"])
        restart_id = state["pending_audit"]["restart_id"]

        # Next tick re-sends the same restart_id; broker acknowledges without a second record.
        self.now += 60.0
        recovered = self._run_watchdog()
        self.assertEqual(recovered["action"], "recovered")
        self.assertEqual(recovered["exit_code"], 0)
        self.assertFalse(self._maintenance_active())
        audits = self._restart_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["restart_id"], restart_id)
        self.assertEqual(audits[0]["outcome"], "restarted")
        self.assertEqual(len(self._systemctl_events()), 1)
        state = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        self.assertIsNone(state["pending_audit"])

    def test_refused_restart_audit_retries_until_acknowledged_and_holds_barrier(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        faults = {
            ("record-adb-restart", None): [
                self._refuse("unavailable"),
                self._raise_without_send(OSError("control socket gone")),
            ]
        }
        with self._rpc_with_faults(faults):
            first = self._run_watchdog(force=True)
            self.assertEqual(first["action"], "barrier_held")
            self.assertEqual(first["reason"], "audit_pending")
            self.assertTrue(self._maintenance_active())
            self.assertEqual(self._restart_audits(), [])

            # Second tick: transport error, still pending, no extra restart.
            self.now += 60.0
            second = self._run_watchdog()
            self.assertEqual(second["action"], "barrier_held")
            self.assertEqual(second["reason"], "audit_pending")
            self.assertTrue(self._maintenance_active())
            self._assert_acquire_refused_for_maintenance("refused-audit-1")
            self.assertEqual(len(self._systemctl_events()), 1)

        self.now += 60.0
        recovered = self._run_watchdog()
        self.assertEqual(recovered["action"], "recovered")
        self.assertFalse(self._maintenance_active())
        self.assertEqual(len(self._restart_audits()), 1)
        self.assertEqual(len(self._systemctl_events()), 1)

    def test_record_adb_restart_is_idempotent_by_restart_id(self):
        owner = "adb-watchdog-test-owner"
        self.broker.maintenance(action="begin", timeout=0, reason="test", owner=owner)
        args = dict(
            owner=owner,
            unit="artemis-shared-adb.service",
            old_pid=1,
            new_pid=2,
            missing_serials=["rig-1"],
            outcome="restarted",
            reason="test",
            restart_id="r-0001",
        )
        first = self.broker.record_adb_restart(**args)
        self.assertTrue(first["recorded"])
        self.assertFalse(first.get("duplicate", False))
        second = self.broker.record_adb_restart(**args)
        self.assertTrue(second["recorded"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self._restart_audits()), 1)

        # A committed record is still acknowledged after the barrier ends (lost response, then end).
        self.broker.maintenance(action="end", owner=owner)
        third = self.broker.record_adb_restart(**args)
        self.assertTrue(third["duplicate"])
        with self.assertRaises(Refused) as ctx:
            self.broker.record_adb_restart(**dict(args, restart_id="r-0002"))
        self.assertEqual(ctx.exception.code, "maintenance_not_yours")
        with self.assertRaises(Refused) as ctx:
            self.broker.record_adb_restart(**dict(args, restart_id=None))
        self.assertEqual(ctx.exception.code, "invalid_request")
        self.assertEqual(len(self._restart_audits()), 1)

    def test_lost_begin_response_is_reconciled_and_never_strands_barrier(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._set_adb_devices([("rig-2", "device")])
        self.assertEqual(self._run_watchdog()["action"], "noop")
        self.now += 121.0

        # Begin commits on the broker, the response is lost, and the immediate end also fails.
        faults = {
            ("maintenance", "begin"): [self._commit_then_raise(TimeoutError("lost begin"))],
            ("maintenance", "end"): [
                self._raise_without_send(OSError("control down")) for _ in range(3)
            ],
        }
        with self._rpc_with_faults(faults):
            res = self._run_watchdog()
        self.assertEqual(res["action"], "barrier_failed")
        self.assertEqual(res["code"], "transport_error")
        self.assertTrue(res["barrier_unreconciled"])
        self.assertEqual(self._systemctl_events(), [])
        self.assertTrue(self._maintenance_active())
        state = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        self.assertIsNotNone(state["barrier"])
        self.assertFalse(state["barrier"]["confirmed"])

        # Next tick reconciles the persisted intent: the stranded barrier is ended, no restart.
        self.now += 60.0
        nxt = self._run_watchdog()
        self.assertEqual(nxt["action"], "deferred")
        self.assertFalse(self._maintenance_active())
        self.assertEqual(self._systemctl_events(), [])
        acq = self.broker.acquire(
            principal="agent",
            run_id="after-reconcile",
            purpose="CHE-test",
            pool="rig",
            device_id="rig-2",
            ttl=300,
            idempotency_key="reconcile-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(acq["state"], "active")

    def test_lost_begin_response_is_ended_in_the_same_run_when_control_answers(self):
        self._plug_usb("rig-1")
        faults = {("maintenance", "begin"): [self._commit_then_raise(TimeoutError("lost begin"))]}
        with self._rpc_with_faults(faults):
            res = self._run_watchdog(force=True)
        self.assertEqual(res["action"], "barrier_failed")
        self.assertEqual(res["code"], "transport_error")
        self.assertFalse(res["barrier_unreconciled"])
        self.assertFalse(self._maintenance_active())
        self.assertEqual(self._systemctl_events(), [])

    def test_crash_after_committed_begin_before_state_persist_is_reconciled(self):
        class Crash(BaseException):
            pass

        self._plug_usb("rig-1")
        faults = {("maintenance", "begin"): [self._commit_then_raise(Crash())]}
        with self._rpc_with_faults(faults):
            with self.assertRaises(Crash):
                self._run_watchdog(force=True)
        self.assertTrue(self._maintenance_active())
        self.assertEqual(self._systemctl_events(), [])

        self.now += 60.0
        res = self._run_watchdog()
        self.assertNotIn(res["action"], {"barrier_held", "barrier_unreconciled"})
        self.assertFalse(self._maintenance_active())
        self.assertEqual(self._systemctl_events(), [])
        acq = self.broker.acquire(
            principal="agent",
            run_id="after-crash",
            purpose="CHE-test",
            pool="rig",
            device_id="rig-1",
            ttl=300,
            idempotency_key="crash-reconcile-1",
            binding={"mode": "remote"},
        )
        self.assertEqual(acq["state"], "active")

    # --- CHE-12525 review round 3 (E5 Reviewer, a11724bb) regressions ---

    def _start_draining_maintenance(self, owner):
        """Acquire a lease and start maintenance begin(owner) in a thread while it drains."""
        lease = self.broker.acquire(
            principal="holder",
            run_id=f"active-{owner}",
            purpose="CHE-drain",
            pool="rig",
            device_id="rig-2",
            ttl=300,
            idempotency_key=f"drain-{owner}",
            binding={"mode": "remote"},
        )
        outcome = {}
        done = threading.Event()

        def call_begin():
            try:
                outcome["resp"] = rpc(
                    self.ctrl_sock,
                    {
                        "op": "maintenance",
                        "args": {"action": "begin", "timeout": 5.0, "owner": owner},
                    },
                )
            except BaseException as exc:  # pragma: no cover - test helper capture
                outcome["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=call_begin, daemon=True)
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with sqlite3.connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT active, owner FROM broker_maintenance WHERE singleton=1"
                ).fetchone()
            if row == (1, owner):
                break
            time.sleep(0.01)
        else:
            raise AssertionError(f"draining maintenance for {owner} never became active")
        self.assertFalse(done.is_set())
        return lease, thread, done, outcome

    def _finish_lease(self, lease, run_id):
        self.broker.release(lease_id=lease["lease_id"], principal="holder", run_id=run_id)
        self.broker.recovery(lease["lease_id"], "fencing", "cleaning")
        self.broker.recovery(lease["lease_id"], "cleaning", "verifying")
        self.broker.verify_release(
            lease["lease_id"], verifier=self.broker.leader_id, evidence="clean", passed=True
        )

    def test_owner_change_while_group_active_never_restarts_adb(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(restore_on_restart=[("rig-1", "device")])
        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["outcome"], "restart_unready")
        self.assertEqual(len(self._systemctl_events()), 1)

        saved = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        old_owner = saved["barrier"]["owner"]
        ended = rpc(
            self.ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": old_owner}}
        )
        self.assertFalse(ended["active"])

        lease, thread, done, outcome = self._start_draining_maintenance("other-owner")
        try:
            self._update_adb_state(adb_calls=[])
            self.now += 601.0
            res = self._run_watchdog()
            self.assertEqual(res["action"], "barrier_failed")
            self.assertEqual(res["code"], "maintenance_not_yours")
            self.assertEqual(res["exit_code"], 1)
            self.assertEqual(len(self._systemctl_events()), 1)
            self.assertEqual(self._adb_calls(), [])
            saved_after = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
            self.assertIsNone(saved_after["barrier"])
        finally:
            self._finish_lease(lease, "active-other-owner")
            self.assertTrue(done.wait(3.0))
            thread.join(timeout=2.0)
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["resp"]["active"])
        rpc(
            self.ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": "other-owner"}}
        )

    def test_check_to_restart_ownership_race_never_restarts_adb(self):
        import adb_watchdog

        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(restore_on_restart=[("rig-1", "device")])
        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["outcome"], "restart_unready")
        self.assertEqual(len(self._systemctl_events()), 1)

        saved = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        old_owner = saved["barrier"]["owner"]
        real_check_ready = adb_watchdog._check_ready
        raced = {}

        def racing_check_ready(*args, **kwargs):
            result = real_check_ready(*args, **kwargs)
            if not raced:
                ended = rpc(
                    self.ctrl_sock,
                    {"op": "maintenance", "args": {"action": "end", "owner": old_owner}},
                )
                self.assertFalse(ended["active"])
                raced["drain"] = self._start_draining_maintenance("race-owner")
            return result

        self.now += 601.0
        with mock.patch.object(adb_watchdog, "_check_ready", side_effect=racing_check_ready):
            res = self._run_watchdog()
        lease, thread, done, outcome = raced["drain"]
        try:
            self.assertEqual(res["action"], "barrier_failed")
            self.assertEqual(res["code"], "maintenance_not_yours")
            self.assertEqual(res["exit_code"], 1)
            self.assertEqual(len(self._systemctl_events()), 1)
            saved_after = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
            self.assertIsNone(saved_after["barrier"])
        finally:
            self._finish_lease(lease, "active-race-owner")
            self.assertTrue(done.wait(3.0))
            thread.join(timeout=2.0)
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["resp"]["active"])
        rpc(self.ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": "race-owner"}})

    def test_undrained_same_owner_barrier_never_restarts_adb(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(restore_on_restart=[("rig-1", "device")])
        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["outcome"], "restart_unready")
        self.assertEqual(len(self._systemctl_events()), 1)

        saved = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        same_owner = saved["barrier"]["owner"]
        ended = rpc(
            self.ctrl_sock, {"op": "maintenance", "args": {"action": "end", "owner": same_owner}}
        )
        self.assertFalse(ended["active"])

        lease, thread, done, outcome = self._start_draining_maintenance(same_owner)
        try:
            self.now += 601.0
            res = self._run_watchdog()
            self.assertEqual(res["action"], "barrier_held")
            self.assertEqual(res["reason"], "drain_pending")
            self.assertEqual(res["exit_code"], 1)
            self.assertEqual(len(self._systemctl_events()), 1)
        finally:
            self._finish_lease(lease, f"active-{same_owner}")
            self.assertTrue(done.wait(3.0))
            thread.join(timeout=2.0)
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["resp"]["active"])

        # Once drained, the next tick proceeds with recovery restart and ends the barrier.
        self._update_adb_state(restore_on_restart=[("rig-1", "device"), ("rig-2", "device")])
        res2 = self._run_watchdog()
        self.assertEqual(res2["action"], "restarted")
        self.assertFalse(self._maintenance_active())

    def test_rotate_lost_response_reconciles_without_losing_barrier(self):
        self._plug_usb("rig-1")
        self._plug_usb("rig-2")
        self._update_adb_state(restore_on_restart=[("rig-1", "device")])
        unready = self._run_watchdog(force=True)
        self.assertEqual(unready["outcome"], "restart_unready")

        self.now += 601.0
        faults = {("maintenance", "rotate"): [self._commit_then_raise(TimeoutError("lost rotate"))]}
        with self._rpc_with_faults(faults):
            res = self._run_watchdog()
        self.assertEqual(res["action"], "barrier_held")
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(len(self._systemctl_events()), 1)
        self.assertTrue(self._maintenance_active())
        saved = json.loads((self.state_dir / "adb-watchdog-state.json").read_text())
        self.assertIsNotNone(saved["barrier"]["pending_owner"])

        self._update_adb_state(restore_on_restart=[("rig-1", "device"), ("rig-2", "device")])
        self.now += 60.0
        res2 = self._run_watchdog()
        self.assertEqual(res2["action"], "restarted")
        self.assertEqual(len(self._systemctl_events()), 2)
        self.assertFalse(self._maintenance_active())

    def test_maintenance_status_and_rotate_enforce_owner_and_drain(self):
        self.broker.maintenance(action="begin", timeout=0, reason="test", owner="owner-a")
        plain = self.broker.maintenance(action="status")
        self.assertTrue(plain["active"])
        self.assertNotIn("owner", plain)

        mine = self.broker.maintenance(action="status", owner="owner-a")
        self.assertTrue(mine["active"])
        self.assertTrue(mine["yours"])
        self.assertTrue(mine["drained"])
        self.assertNotIn("owner", mine)

        other = self.broker.maintenance(action="status", owner="owner-b")
        self.assertTrue(other["active"])
        self.assertFalse(other["yours"])
        self.assertTrue(other["drained"])
        self.assertNotIn("owner", other)

        with self.assertRaises(Refused) as ctx:
            self.broker.maintenance(action="rotate", owner="owner-b", next_owner="owner-c")
        self.assertEqual(ctx.exception.code, "maintenance_not_yours")

        rotated = self.broker.maintenance(action="rotate", owner="owner-a", next_owner="owner-c")
        self.assertTrue(rotated["active"])
        self.assertTrue(rotated["drained"])
        with self.assertRaises(Refused) as ctx:
            self.broker.maintenance(action="end", owner="owner-a")
        self.assertEqual(ctx.exception.code, "maintenance_not_yours")
        ended = self.broker.maintenance(action="end", owner="owner-c")
        self.assertFalse(ended["active"])


if __name__ == "__main__":
    unittest.main()
