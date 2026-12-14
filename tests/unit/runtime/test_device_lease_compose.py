"""Production `serve` composition (CHE-5297 slice A); fake devices, recovery and claims."""

import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from broker import Broker, Device, DeviceRegistry, Refused
import compose
from compose import CompositionError
import daemon

LEADER = "8b5fe946-257a-460d-b5ea-53d9b85ad96f"


class FakeRecovery:
    def fence(self, group, *, timeout):
        return True

    def undo(self, group, change, *, timeout):
        return True


class NoFence:
    def undo(self, group, change, *, timeout):
        return True


def registry(*, relay_alias=None):
    return DeviceRegistry(
        [
            Device("rig-1", ("usb-rig-1",), restricted=False, identity_confirmed=True),
            Device(
                "rig-2",
                (relay_alias,) if relay_alias else (),
                restricted=False,
                identity_confirmed=True,
            ),
            Device("spare-1", pool="spare"),
        ]
    )


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)
        (self.root / "locks").mkdir()
        self.write_admitted({"rig-1": "usb-rig-1", "rig-2": "rig-2"})
        self.write_json("android.json", {"observed_at": time.time(), "claims": []})
        self.config = {
            "admitted": {"path": str(self.root / "admitted.json"), "max_age_seconds": 60},
            "artemis_locks_dir": str(self.root / "locks"),
            "android_claims": {"source": "ledger", "max_age_seconds": 60},
            "guard_path": str(self.root / "claims.guard"),
            "recovery": {
                "adapter": "owned",
                "owner": "ops-fixture",
                "ops_issue": "CHE-fixture-ops",
            },
            "leader_control_socket": str(self.root / "leader" / "control.sock"),
            "leader_id": LEADER,
        }

    def write_json(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload))
        os.chmod(path, 0o600)
        return path

    def write_admitted(self, devices, age=0):
        now = time.time() - age
        self.write_json(
            "admitted.json",
            {
                "generation": 1,
                "devices": [
                    {
                        "device_id": key,
                        "endpoint": endpoint,
                        "state": "device",
                        "observed_at": now,
                        "grant": {
                            "reference": "CHE-fixture",
                            "observed_at": now,
                            "expires_at": now + 300,
                        },
                    }
                    for key, endpoint in devices.items()
                ],
            },
        )

    def config_file(self, config=None):
        return self.write_json("composition.json", self.config if config is None else config)

    def composed_broker(self, *, relay_alias=None):
        device_registry = registry(relay_alias=relay_alias)
        composed = compose.compose(
            self.config_file(), device_registry, db_path=self.root / "leases.sqlite3"
        )
        broker = Broker(self.root / "leases.sqlite3", device_registry, **composed["broker"])
        broker.snapshot_io = lambda device_id, endpoint: {
            "packages": {},
            "settings": {
                "airplane_mode_on": "0",
                "wifi_on": "1",
                "stay_on_while_plugged_in": "3",
                "screen_brightness": "128",
                "screen_off_timeout": "60000",
                "auto_time": "1",
                "adb_enabled": "1",
            },
            "account_count": 0,
            "forwards": {"forward": {}, "reverse": {}},
        }
        broker.inventory()
        composed["ledger"].census(
            generation=1,
            observed_at=time.time(),
            complete=True,
            writers=["android", "artemis"],
            claims=[],
        )
        return broker, composed

    def test_startup_worker_is_explicit_owner_composition_and_unknown_adapter_refuses(self):
        from startup import LinuxStartupIO

        path = self.root / "leases.sqlite3"
        self.assertIsNone(
            compose.compose(self.config_file(), registry(), db_path=path)["broker"]["startup_io"]
        )
        bindings = self.root / "bindings"
        bindings.mkdir(mode=0o700)
        self.config["managed_bindings_dir"] = str(bindings)
        self.config["startup"] = {"path": str(self.root / "startup.json"), "max_age_seconds": 60}
        self.assertIsNone(
            compose.compose(self.config_file(), registry(), db_path=path)["broker"]["startup_io"]
        )
        worker = {
            "adapter": "linux-paused",
            "host_preflight": {"path": str(self.root / "shared-adb.json"), "max_age_seconds": 60},
        }
        self.config["startup"]["worker"] = worker
        with patch("compose.os", wraps=os) as host_os:
            host_os.geteuid.return_value = 1000
            with self.assertRaisesRegex(CompositionError, "requires root.*full host /proc"):
                compose.compose(self.config_file(), registry(), db_path=path)
        with patch("compose.os", wraps=os) as host_os:
            host_os.geteuid.return_value = 0
            got = compose.compose(self.config_file(), registry(), db_path=path)
        self.assertIsInstance(got["broker"]["startup_io"], LinuxStartupIO)
        worker["adapter"] = "arbitrary"
        with self.assertRaises(CompositionError):
            compose.compose(self.config_file(), registry(), db_path=path)

    def take(self, broker, **changes):
        request = dict(
            principal="agent",
            run_id="run-1",
            purpose="CHE-fixture",
            ttl=300,
            idempotency_key="k",
        )
        request.update(changes)
        return broker.acquire(**request)

    def test_every_missing_composition_input_refuses(self):
        paths = [
            ("admitted",),
            ("admitted", "max_age_seconds"),
            ("artemis_locks_dir",),
            ("android_claims",),
            ("android_claims", "source"),
            ("guard_path",),
            ("recovery",),
            ("recovery", "adapter"),
            ("recovery", "owner"),
            ("recovery", "ops_issue"),
            ("leader_control_socket",),
            ("leader_id",),
        ]
        for path in paths:
            with self.subTest(missing=".".join(path)):
                config = json.loads(json.dumps(self.config))
                parent = config
                for key in path[:-1]:
                    parent = parent[key]
                del parent[path[-1]]
                with self.assertRaises(CompositionError) as caught:
                    compose.compose(
                        self.config_file(config), registry(), db_path=self.root / "leases.sqlite3"
                    )
                self.assertIn(path[0], str(caught.exception))

    def test_managed_registry_is_owner_configured_and_optional(self):
        broker, _ = self.composed_broker()
        self.assertIsNone(broker.managed_runs)
        directory = self.root / "managed-runs"
        directory.mkdir(mode=0o700)
        self.config["managed_bindings_dir"] = str(directory)
        broker, _ = self.composed_broker()
        self.assertIsNotNone(broker.managed_runs)
        for value in ("relative", "", 123, str(self.root / "missing")):
            self.config["managed_bindings_dir"] = value
            with self.subTest(value=value), self.assertRaises(CompositionError):
                self.composed_broker()

    def test_recovery_adapter_without_fence_refuses(self):
        self.config["recovery"]["adapter"] = "test_device_lease_compose:NoFence"
        with self.assertRaises(CompositionError):
            compose.compose(self.config_file(), registry())

    def test_group_writable_composition_file_refuses(self):
        path = self.config_file()
        os.chmod(path, 0o620)
        with self.assertRaises(CompositionError):
            compose.compose(path, registry())

    def test_serve_refuses_partial_composition_before_binding(self):
        config = dict(self.config)
        del config["android_claims"]
        state = self.root / "state"
        err = io.StringIO()
        with redirect_stderr(err):
            code = daemon.main(
                ["serve", "--state-dir", str(state), "--composition", str(self.config_file(config))]
            )
        self.assertEqual(code, 2)
        self.assertIn("android_claims", err.getvalue())
        self.assertFalse((state / "broker.sock").exists())

    def test_composed_broker_admits_only_with_fresh_readiness_and_no_claims(self):
        broker, _ = self.composed_broker()
        got = self.take(broker, device_id="rig-1")
        self.assertEqual(got["devices"][0]["endpoint"], "usb-rig-1")
        inventory = {d["device_id"]: d for d in broker.inventory()["devices"]}
        self.assertTrue(inventory["rig-2"]["eligible"])
        self.assertEqual(inventory["spare-1"]["reason"], "restricted")

        self.write_admitted({"rig-1": "usb-rig-1", "rig-2": "rig-2"}, age=120)
        refused = self.assertRaises(Refused)
        with refused:
            self.take(broker, run_id="run-2", idempotency_key="k2", device_id="rig-2")
        self.assertEqual(refused.exception.code, "impossible_batch")
        self.assertEqual(broker.admitted, {})

    def test_artemis_lock_and_android_claim_block_their_devices(self):
        broker, _ = self.composed_broker()
        lock = self.root / "locks" / "artemis-device-rig-2.lock"
        lock.write_text(json.dumps({"device_id": "rig-2", "pid": 1}))
        # The structured source owns the Android claim, not the JSON fixture.
        _["ledger"].claim("usb-rig-1", owner="android", run_id="r", reference="CHE-fixture")
        rows = {d["device_id"]: d for d in broker.inventory()["devices"]}
        self.assertTrue(rows["rig-1"]["claimed"])
        self.assertTrue(rows["rig-2"]["claimed"])
        with self.assertRaises(Refused) as caught:
            self.take(broker, device_id="rig-1")
        self.assertEqual(caught.exception.code, "device_busy")

    def test_unreadable_artemis_lock_closes_admission(self):
        broker, _ = self.composed_broker()
        (self.root / "locks" / "artemis-device-rig-2.lock").write_text("{partial")
        self.assertFalse(broker.inventory()["admission_available"])

    def test_webusb_lock_blocks_canonical_broker_claim(self):
        alias = "webusb:" + "b" * 64
        broker, composed = self.composed_broker(relay_alias=alias)
        lock = self.root / "locks" / "artemis-device-relay.lock"
        lock.write_text(json.dumps({"device_id": "127.0.0.1:44903", "webusb_claim_alias": alias}))
        rows = {device["device_id"]: device for device in broker.inventory()["devices"]}
        self.assertTrue(rows["rig-2"]["claimed"])
        self.assertFalse(rows["rig-1"]["claimed"])
        with self.assertRaisesRegex(ValueError, "device owned by SDK"):
            composed["ledger"].claim("rig-2", owner="android", run_id="run", reference="test")

    def test_guard_is_held_while_claim_sources_are_read(self):
        broker, _ = self.composed_broker()
        observed = []

        def probe():
            fd = os.open(self.root / "claims.guard", os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed.append("free")
            except BlockingIOError:
                observed.append("held")
            finally:
                os.close(fd)
            return []

        broker.admission_sources["android"] = probe
        broker.inventory()
        self.assertEqual(observed, ["held"])

    def test_leader_control_socket_verifies_release_and_holder_socket_cannot(self):
        broker, composed = self.composed_broker()
        identity = {"mode": "local", "pid": 1234, "process_start": "42", "boot_id": "fixture"}
        broker.run_probe = lambda binding: True
        group = self.take(broker, device_id="rig-1", binding=identity)
        broker.record_change(
            lease_id=group["lease_id"],
            principal="agent",
            run_id="run-1",
            change={
                "kind": "work",
                "device_id": "rig-1",
                "complete": True,
                "processes": [identity],
                "forwards": [],
            },
        )
        broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        live = {identity["pid"]: identity}

        def stop(identity, timeout):
            live.pop(identity["pid"])
            return True

        def fake_adb(_group, _device_id, args, _timeout):
            if args == ["shell", "settings", "get", "system", "screen_brightness"]:
                return "128\n"
            if args == ["shell", "settings", "get", "global", "stay_on_while_plugged_in"]:
                return "3\n"
            return ""

        with (
            patch.object(broker.recovery_io, "_daemon_pid", return_value=999),
            patch.object(broker.recovery_io, "_descendants", return_value=set()),
            patch.object(broker.recovery_io, "_identity", side_effect=lambda pid: live.get(pid)),
            patch.object(broker.recovery_io, "_stop", side_effect=stop),
            patch.object(broker.recovery_io, "_adb", side_effect=fake_adb),
        ):
            broker.maintain()
        state = self.root / "state"
        holder = daemon.BrokerServer(state, broker)
        control = daemon.ControlServer(composed["leader_control_socket"], broker)
        worker = threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            with self.assertRaises(Refused):
                holder.dispatch({"op": "verify-release", "args": {"lease_id": group["lease_id"]}})
            with self.assertRaisesRegex(Refused, "leader_required"):
                broker.verify_release(
                    group["lease_id"],
                    verifier="5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                    evidence="retired identity",
                    passed=True,
                )
            self.assertEqual((self.root / "leader").stat().st_mode & 0o777, 0o700)
            done = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/device-lease/device-lease"),
                    "--control-socket",
                    str(composed["leader_control_socket"]),
                    "verify-release",
                    "--lease-id",
                    group["lease_id"],
                    "--verifier",
                    LEADER,
                    "--evidence",
                    "CHE-fixture#evidence",
                    "--passed",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            control.shutdown()
            worker.join(timeout=5)
            control.server_close()
            holder.server_close()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["state"], "released")


if __name__ == "__main__":
    unittest.main()
