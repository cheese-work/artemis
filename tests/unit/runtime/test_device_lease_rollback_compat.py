"""D4d rollback compatibility tests against hash-pinned 3db7d90b sources (CHE-12528 / CHE-12410)."""

import hashlib
import json
import os
from pathlib import Path
import shutil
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

from broker import Broker, Device, DeviceRegistry, process_identity
from device_lease.claims import ClaimLedger

FIXTURE_COMMIT = "3db7d90b78ddca84de5b2f043f96d278e1289ef4"
FIXTURE_ROOT = ROOT / "tests/fixtures/device_lease/3db7d90b"

PINNED_SHA256 = {
    "device_lease/__init__.py": "5b806543e28b90cfc4f16c822c2347f9c9f9d1cbd4d63179a11b6cc1f512af0c",
    "device_lease/claims.py": "e20cd9f6f61fdad0f595c02c77e6db232302e7c5cb92132982714c878786906b",
    "device_lease/transport.py": "0d47d30ecffaefef444e9f19a5b83413c987ac4bc325bf99c31d439831b60522",
    "tools/device-lease/audit.py": "1c0eec5d7fb924871a779e61a8495c13b91f648603b24cb50b1914500f6ec3ba",
    "tools/device-lease/authority.py": "8a6e2197156cbe867a588663f19fe32a7602910e357709e350b15e5fd4be93da",
    "tools/device-lease/broker.py": "4fce0f97fb5b414caa37f269d6eac9cf7db78cf5d7ce8022983fefd01daf903d",
    "tools/device-lease/compose.py": "f54ab4977367f013d31d7166668dd657f3c69e404d8fed34c7041f2644bb3d25",
    "tools/device-lease/daemon.py": "34f1de5c952a212797dea3b3f022593b28826d50254580951bc64891c50d8f3a",
    "tools/device-lease/device-lease": "70f84e988ce46a5acff7c34e7b57d1d39c9eaa0e3595ff74b602968e41c52f20",
    "tools/device-lease/managed_runs.py": "9a5f3ea3939e6f168655373a69dff411817520ec4850918c1455941b5958b226",
    "tools/device-lease/owned_recovery.py": "d73a414c9e3d4e9281de1de5250646006d8bc3e7926ac2ab2e377cb63f736314",
    "tools/device-lease/recovery.py": "0d34bb7980ed188997a0122bc3ab5e719c33b019742684c0ad73e9cec12b478c",
    "tools/device-lease/refresh.py": "270530c22ba4ae62e3cf48321073ce4c8df0b7ff59717b59e25142d37775cc2b",
    "tools/device-lease/registry.py": "5abf3a4d04b0cb3a03aecb75932cac457c24190973984e9181d8f815299a0855",
    "tools/device-lease/remote_adb.py": "c677a740f0c9520a7130e884bec056857827e16b30453ab1a78a26845b3e3444",
    "tools/device-lease/remote_attestation.py": "219ec1d288746a3f2f46b722e753f4704733af731e48b0d87644121d3bf00ea2",
    "tools/device-lease/remote_broker.py": "bc4aa27ff370f37fea650ebbe19b47dad4fc92d158bc3bbb698c572eeda4901f",
    "tools/device-lease/resume.py": "dac39c9ea8818529eefed4ab151307e21b28721ab131e28dde4a979b74b4a244",
    "tools/device-lease/shadow.py": "fb584762cfdd48e6fe6c58b72860408b8a0fa60ad2de24836c6c2e62e3d0349a",
    "tools/device-lease/startup.py": "f12a471595a1d5c97194206c7f8cca2a1444f6db3602a0faad0b9dc6072736d8",
    "tools/device-lease/work_handoff.py": "9f132e3e73509b307d23c22f5dbf52372a61f744e5e7ae47190de83c45d1aecc",
}

VALID_SNAPSHOT = {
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


def _assert_pinned_fixture():
    if not FIXTURE_ROOT.is_dir():
        raise AssertionError(f"missing 3db7d90b fixture directory: {FIXTURE_ROOT}")
    sums_path = FIXTURE_ROOT / "SHA256SUMS"
    if not sums_path.is_file():
        raise AssertionError(f"missing fixture SHA256SUMS: {sums_path}")
    recorded = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split("  ", 1)
        recorded[rel] = digest
    if recorded != PINNED_SHA256:
        raise AssertionError("fixture SHA256SUMS does not match pinned 3db7d90b digests")
    for rel, expected_sha in PINNED_SHA256.items():
        path = FIXTURE_ROOT / rel
        if not path.is_file():
            raise AssertionError(f"missing pinned fixture file: {path}")
        actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise AssertionError(
                f"pinned fixture digest mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )


def _table_schemas(db_path):
    with sqlite3.connect(db_path) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        ]
        return {
            table: [tuple(row) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            for table in tables
        }


def _assert_3db7d90b_tables_unchanged(before_schemas, after_db):
    after_schemas = _table_schemas(after_db)
    for table, expected_cols in before_schemas.items():
        if table not in after_schemas:
            raise AssertionError(f"missing 3db7d90b table after migration: {table}")
        if after_schemas[table] != expected_cols:
            raise AssertionError(
                f"PRAGMA table_info changed for {table}: "
                f"before={expected_cols}, after={after_schemas[table]}"
            )


def _init_3db7d90b_db(db_path, guard_path, registry_path, locks_dir):
    """Initialize a fresh database using only the hash-pinned 3db7d90b fixture code."""
    _assert_pinned_fixture()
    script = "\n".join(
        [
            "import sys",
            f"sys.path.insert(0, {str(FIXTURE_ROOT)!r})",
            f"sys.path.insert(0, {str(FIXTURE_ROOT / 'tools/device-lease')!r})",
            "from broker import Broker",
            "from compose import FileGuard",
            "from device_lease.claims import ClaimLedger",
            "from registry import DeviceRegistry",
            f"registry = DeviceRegistry.load({str(registry_path)!r})",
            f"guard = FileGuard({str(guard_path)!r})",
            f"Broker({str(db_path)!r}, registry, admission_guard=guard).ensure_schema()",
            f"ClaimLedger({str(db_path)!r}, guard, registry, {str(locks_dir)!r})",
        ]
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONUTF8": "1",
    }
    res = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(f"3db7d90b schema init failed: {res.stderr}")


def _write_private_json(path, payload):
    path = Path(path)
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    return path


class RollbackCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry_data = [
            {
                "device_id": "a",
                "aliases": ["usb-a"],
                "pool": "rig",
                "restricted": False,
                "identity_confirmed": True,
            }
        ]
        self.registry = DeviceRegistry.load(
            _write_private_json(self.root / "registry.json", self.registry_data)
        )

    def _migrate_with_new_code(self, db_path, guard_path, locks_dir):
        """Migrate db_path with HEAD Broker + ClaimLedger and exercise new tables."""
        from compose import FileGuard

        guard = FileGuard(guard_path)
        broker = Broker(
            db_path,
            self.registry,
            admitted={"a": "usb-a"},
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=guard,
            recovery_owner="sol-200k-fixture",
            ops_issue="CHE-5042",
            snapshot_io=lambda _dev, _ep: VALID_SNAPSHOT,
        )
        broker.ensure_schema()
        ClaimLedger(db_path, guard, self.registry, locks_dir)

        # Exercise HEAD-only tables (broker_maintenance, broker_snapshots) and drain clean.
        begun = broker.maintenance(action="begin", reason="d4d-mig", owner="d4d-owner")
        self.assertTrue(begun["active"])
        ended = broker.maintenance(action="end", owner="d4d-owner")
        self.assertFalse(ended["active"])

        group = broker.acquire(
            principal="agent",
            agent_id="agent",
            issue_id="CHE-12528",
            run_id="head-mig-run",
            purpose="CHE-12528",
            pool="rig",
            device_id="a",
            ttl=300,
            idempotency_key="head-mig-1",
            binding=process_identity(os.getpid()),
        )
        broker.release(lease_id=group["lease_id"], principal="agent", run_id="head-mig-run")
        broker.recovery(group["lease_id"], "fencing", "cleaning")
        broker.recovery(group["lease_id"], "cleaning", "verifying")
        verified = broker.verify_release(
            group["lease_id"], verifier=broker.leader_id, evidence="clean", passed=True
        )
        self.assertEqual(verified["state"], "released")

    def _setup_fake_toolchain(self, bin_dir, adb_log):
        bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fake_adb = bin_dir / "adb"
        fake_adb.write_text(
            "\n".join(
                [
                    "#!/usr/bin/env python3",
                    "import json, sys",
                    f"log_path = {str(adb_log)!r}",
                    "args = sys.argv[1:]",
                    "with open(log_path, 'a', encoding='utf-8') as fh:",
                    "    fh.write(json.dumps(args) + '\\n')",
                    "if args[-2:] == ['forward', '--list'] or args[-2:] == ['reverse', '--list']:",
                    "    print('')",
                    "elif len(args) >= 6 and args[2:5] == ['shell', 'settings', 'get']:",
                    "    print('100')",
                    "else:",
                    "    print('')",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        fake_adb.chmod(0o700)

        fake_multica = bin_dir / "multica"
        fake_multica.write_text(
            "\n".join(
                [
                    "#!/usr/bin/env python3",
                    "import json, sys",
                    "if sys.argv[1:] == ['daemon', 'status', '--output', 'json']:",
                    "    print(json.dumps({'status': 'running', 'pid': 999999}))",
                    "    raise SystemExit(0)",
                    "raise SystemExit(1)",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        fake_multica.chmod(0o700)

    def _run_old_broker_cycle(self, case_dir, *, seed_db=None, add_column_defect=False):
        """Start 3db7d90b broker on migrated DB and run grant, release, quarantine, recovery, verify."""
        _assert_pinned_fixture()
        case_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_dir = case_dir / "state"
        state_dir.mkdir(mode=0o700)
        ctrl_dir = case_dir / "ctrl"
        ctrl_dir.mkdir(mode=0o700)
        ctrl_sock = ctrl_dir / "control.sock"
        locks_dir = case_dir / "locks"
        locks_dir.mkdir(mode=0o700)
        guard_path = case_dir / "claims.guard"
        registry_path = _write_private_json(case_dir / "registry.json", self.registry_data)
        db_path = state_dir / "leases.sqlite3"

        # 1) Create a 3db7d90b DB, then migrate it with HEAD code (or copy an already-migrated DB).
        if seed_db is None:
            _init_3db7d90b_db(db_path, guard_path, registry_path, locks_dir)
            self._migrate_with_new_code(db_path, guard_path, locks_dir)
        else:
            shutil.copy2(seed_db, db_path)
        if add_column_defect:
            with sqlite3.connect(db_path) as conn:
                conn.execute("ALTER TABLE broker_groups ADD COLUMN run_identity TEXT")

        now = time.time()
        admitted_path = _write_private_json(
            case_dir / "admitted.json",
            {
                "generation": 1,
                "devices": [
                    {
                        "device_id": "a",
                        "endpoint": "usb-a",
                        "state": "device",
                        "observed_at": now,
                        "grant": {
                            "reference": "grant-a",
                            "observed_at": now,
                            "expires_at": now + 3600,
                        },
                    }
                ],
            },
        )
        leader_id = "5cd75ce5-d323-4004-9779-7e2ccf16bde4"
        recovery_owner = "sol-200k-fixture"
        ops_issue = "CHE-5042"
        composition_path = _write_private_json(
            case_dir / "composition.json",
            {
                "admitted": {"path": str(admitted_path), "max_age_seconds": 300},
                "artemis_locks_dir": str(locks_dir),
                "android_claims": {"source": "ledger", "max_age_seconds": 300},
                "guard_path": str(guard_path),
                "recovery": {
                    "adapter": "owned",
                    "owner": recovery_owner,
                    "ops_issue": ops_issue,
                },
                "leader_control_socket": str(ctrl_sock),
                "leader_id": leader_id,
            },
        )
        census_path = _write_private_json(
            case_dir / "census.json",
            {
                "generation": 1,
                "observed_at": now,
                "complete": True,
                "writers": ["android", "artemis"],
                "claims": [],
            },
        )

        adb_log = case_dir / "adb.log"
        bin_dir = case_dir / "bin"
        self._setup_fake_toolchain(bin_dir, adb_log)
        env = {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "PYTHONUTF8": "1",
        }
        cli = str(FIXTURE_ROOT / "tools/device-lease/device-lease")

        def run_cli(args, *, check=True):
            res = subprocess.run(
                [sys.executable, cli, *args],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            if check and res.returncode != 0:
                raise RuntimeError(
                    f"3db7d90b CLI {args} failed (rc={res.returncode}): "
                    f"stdout={res.stdout!r} stderr={res.stderr!r}"
                )
            return res

        # Seed fresh claim census with the 3db7d90b CLI.
        run_cli(
            [
                "census-android-claims",
                "--composition",
                str(composition_path),
                "--registry",
                str(registry_path),
                "--state-dir",
                str(state_dir),
                "--input",
                str(census_path),
            ]
        )

        serve_proc = subprocess.Popen(
            [
                sys.executable,
                cli,
                "serve",
                "--state-dir",
                str(state_dir),
                "--registry",
                str(registry_path),
                "--composition",
                str(composition_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        holder1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        holder2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            # Wait for both holder and control sockets to accept connections.
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                if serve_proc.poll() is not None:
                    out, err = serve_proc.communicate(timeout=5)
                    raise RuntimeError(f"3db7d90b serve exited early: {out}\n{err}")
                if (state_dir / "broker.sock").exists() and ctrl_sock.exists():
                    probe = run_cli(
                        ["--socket", str(state_dir / "broker.sock"), "inventory"], check=False
                    )
                    if probe.returncode == 0:
                        break
                time.sleep(0.05)
            else:
                raise RuntimeError("3db7d90b serve sockets did not become ready")

            # Lease 1: old 3db7d90b behaviour (no work manifest -> release fences to quarantine),
            # then quarantine recovery -> verifying -> leader verify -> released.
            acq1 = json.loads(
                run_cli(
                    [
                        "--socket",
                        str(state_dir / "broker.sock"),
                        "acquire",
                        "--principal",
                        "agent",
                        "--agent-id",
                        "agent",
                        "--issue-id",
                        "CHE-12528",
                        "--run-id",
                        "old-run-1",
                        "--purpose",
                        "CHE-12528",
                        "--pool",
                        "rig",
                        "--device-id",
                        "a",
                        "--ttl",
                        "300",
                        "--idempotency-key",
                        "old-acq-1",
                        "--pid",
                        str(holder1.pid),
                    ]
                ).stdout
            )
            self.assertEqual(acq1["state"], "active")
            lease1 = acq1["lease_id"]

            rel1 = json.loads(
                run_cli(
                    [
                        "--socket",
                        str(state_dir / "broker.sock"),
                        "release",
                        "--principal",
                        "agent",
                        "--run-id",
                        "old-run-1",
                        "--lease-id",
                        lease1,
                    ]
                ).stdout
            )
            self.assertEqual(rel1["state"], "fencing")

            quarantine_deadline = time.monotonic() + 60.0
            while time.monotonic() < quarantine_deadline:
                st1 = json.loads(
                    run_cli(
                        [
                            "--socket",
                            str(state_dir / "broker.sock"),
                            "status",
                            "--principal",
                            "agent",
                            "--run-id",
                            "old-run-1",
                            "--lease-id",
                            lease1,
                        ]
                    ).stdout
                )
                if st1["state"] == "quarantine":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(f"lease1 did not reach quarantine: last={st1}")
            self.assertEqual(st1["recovery_owner"], recovery_owner)
            self.assertEqual(st1["ops_issue"], ops_issue)

            rec1 = json.loads(
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "recover-quarantine",
                        "--lease-id",
                        lease1,
                        "--recovery-owner",
                        recovery_owner,
                        "--evidence",
                        "recovered-in-3db7d90b",
                    ]
                ).stdout
            )
            self.assertEqual(rec1["state"], "verifying")

            ver1 = json.loads(
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "verify-release",
                        "--lease-id",
                        lease1,
                        "--verifier",
                        leader_id,
                        "--evidence",
                        "verified-in-3db7d90b",
                        "--passed",
                    ]
                ).stdout
            )
            self.assertEqual(ver1["state"], "released")

            # Lease 2: with work + setting manifest so fake adb recovery path and
            # failed leader verify -> quarantine -> recovery -> passed verify also run.
            acq2 = json.loads(
                run_cli(
                    [
                        "--socket",
                        str(state_dir / "broker.sock"),
                        "acquire",
                        "--principal",
                        "agent",
                        "--agent-id",
                        "agent",
                        "--issue-id",
                        "CHE-12528",
                        "--run-id",
                        "old-run-2",
                        "--purpose",
                        "CHE-12528",
                        "--pool",
                        "rig",
                        "--device-id",
                        "a",
                        "--ttl",
                        "300",
                        "--idempotency-key",
                        "old-acq-2",
                        "--pid",
                        str(holder2.pid),
                    ]
                ).stdout
            )
            self.assertEqual(acq2["state"], "active")
            lease2 = acq2["lease_id"]
            work_path = _write_private_json(
                case_dir / "work2.json",
                {
                    "kind": "work",
                    "device_id": "a",
                    "complete": True,
                    "processes": [process_identity(holder2.pid)],
                    "forwards": [],
                },
            )
            setting_path = _write_private_json(
                case_dir / "setting2.json",
                {
                    "kind": "setting",
                    "device_id": "a",
                    "name": "brightness",
                    "before": "100",
                    "after": "100",
                },
            )
            for change_path in (work_path, setting_path):
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "record-change",
                        "--lease-id",
                        lease2,
                        "--principal",
                        "agent",
                        "--run-id",
                        "old-run-2",
                        "--change-file",
                        str(change_path),
                    ]
                )

            run_cli(
                [
                    "--socket",
                    str(state_dir / "broker.sock"),
                    "release",
                    "--principal",
                    "agent",
                    "--run-id",
                    "old-run-2",
                    "--lease-id",
                    lease2,
                ]
            )
            verify_deadline = time.monotonic() + 60.0
            while time.monotonic() < verify_deadline:
                st2 = json.loads(
                    run_cli(
                        [
                            "--socket",
                            str(state_dir / "broker.sock"),
                            "status",
                            "--principal",
                            "agent",
                            "--run-id",
                            "old-run-2",
                            "--lease-id",
                            lease2,
                        ]
                    ).stdout
                )
                if st2["state"] == "verifying":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(f"lease2 did not reach verifying: last={st2}")

            fail_ver2 = json.loads(
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "verify-release",
                        "--lease-id",
                        lease2,
                        "--verifier",
                        leader_id,
                        "--evidence",
                        "needs-recovery",
                        "--failed",
                    ]
                ).stdout
            )
            self.assertEqual(fail_ver2["state"], "quarantine")

            rec2 = json.loads(
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "recover-quarantine",
                        "--lease-id",
                        lease2,
                        "--recovery-owner",
                        recovery_owner,
                        "--evidence",
                        "recovered-2",
                    ]
                ).stdout
            )
            self.assertEqual(rec2["state"], "verifying")

            pass_ver2 = json.loads(
                run_cli(
                    [
                        "--control-socket",
                        str(ctrl_sock),
                        "verify-release",
                        "--lease-id",
                        lease2,
                        "--verifier",
                        leader_id,
                        "--evidence",
                        "clean-2",
                        "--passed",
                    ]
                ).stdout
            )
            self.assertEqual(pass_ver2["state"], "released")
            adb_calls = [
                json.loads(line)
                for line in adb_log.read_text(encoding="utf-8").splitlines()
                if line
            ]
            self.assertIn(["-s", "usb-a", "forward", "--list"], adb_calls)
            self.assertIn(["-s", "usb-a", "reverse", "--list"], adb_calls)
            self.assertIn(
                ["-s", "usb-a", "shell", "settings", "get", "system", "screen_brightness"],
                adb_calls,
            )
        finally:
            for proc in (holder1, holder2):
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
            if serve_proc.poll() is None:
                serve_proc.terminate()
            _, serve_err = serve_proc.communicate(timeout=10)

        self.assertNotIn("OperationalError", serve_err)
        self.assertNotIn("Traceback", serve_err)

    def test_pragma_table_info_unchanged_before_and_after_migration(self):
        before_db = self.root / "before.sqlite3"
        migrated_db = self.root / "migrated.sqlite3"
        fresh_db = self.root / "fresh.sqlite3"
        guard_path = self.root / "schema.guard"
        locks_dir = self.root / "schema-locks"
        locks_dir.mkdir(mode=0o700)
        registry_path = _write_private_json(self.root / "schema-registry.json", self.registry_data)

        _init_3db7d90b_db(before_db, guard_path, registry_path, locks_dir)
        before_schemas = _table_schemas(before_db)
        self.assertIn("broker_groups", before_schemas)
        self.assertIn("broker_devices", before_schemas)
        self.assertIn("android_claims", before_schemas)

        shutil.copy2(before_db, migrated_db)
        from compose import FileGuard

        self._migrate_with_new_code(migrated_db, guard_path, locks_dir)
        _assert_3db7d90b_tables_unchanged(before_schemas, migrated_db)

        fresh_guard = FileGuard(self.root / "fresh.guard")
        Broker(fresh_db, self.registry, admission_guard=fresh_guard).ensure_schema()
        ClaimLedger(fresh_db, fresh_guard, self.registry, locks_dir)
        _assert_3db7d90b_tables_unchanged(before_schemas, fresh_db)

        # Confirm a deliberately added column fails the PRAGMA table_info diff.
        mutated_db = self.root / "mutated.sqlite3"
        shutil.copy2(migrated_db, mutated_db)
        with sqlite3.connect(mutated_db) as conn:
            conn.execute("ALTER TABLE broker_groups ADD COLUMN run_identity TEXT")
        with self.assertRaises(AssertionError):
            _assert_3db7d90b_tables_unchanged(before_schemas, mutated_db)

    def test_old_3db7d90b_broker_runs_on_migrated_db_and_fails_on_added_column(self):
        seed_dir = self.root / "seed"
        seed_dir.mkdir(mode=0o700)
        seed_locks = seed_dir / "locks"
        seed_locks.mkdir(mode=0o700)
        seed_db = seed_dir / "migrated.sqlite3"
        seed_reg = _write_private_json(seed_dir / "registry.json", self.registry_data)
        _init_3db7d90b_db(seed_db, seed_dir / "claims.guard", seed_reg, seed_locks)
        self._migrate_with_new_code(seed_db, seed_dir / "claims.guard", seed_locks)

        self._run_old_broker_cycle(
            self.root / "compat-ok", seed_db=seed_db, add_column_defect=False
        )

        with self.assertRaises(RuntimeError) as caught:
            self._run_old_broker_cycle(
                self.root / "compat-added-col", seed_db=seed_db, add_column_defect=True
            )
        self.assertIn("'acquire'", str(caught.exception))
        self.assertIn("internal_error", str(caught.exception))

        # Verify the underlying 3db7d90b Broker.acquire SQLite OperationalError directly.
        bad_db = self.root / "compat-added-col/state/leases.sqlite3"
        probe_script = "\n".join(
            [
                "import os, sys",
                f"sys.path.insert(0, {str(FIXTURE_ROOT)!r})",
                f"sys.path.insert(0, {str(FIXTURE_ROOT / 'tools/device-lease')!r})",
                "from broker import Broker, process_identity",
                "from compose import FileGuard",
                "from registry import DeviceRegistry",
                f"reg = DeviceRegistry.load({str(seed_reg)!r})",
                f"guard = FileGuard({str(self.root / 'compat-added-col/claims.guard')!r})",
                f"b = Broker({str(bad_db)!r}, reg, admitted={{'a': 'usb-a'}}, "
                "admission_sources={'artemis': lambda: [], 'android': lambda: []}, "
                "admission_guard=guard)",
                "b.acquire(principal='agent', agent_id='agent', issue_id='CHE-12528', "
                "run_id='direct-bad', purpose='CHE-12528', pool='rig', device_id='a', "
                "ttl=300, idempotency_key='direct-bad', binding=process_identity(os.getpid()))",
            ]
        )
        probe_res = subprocess.run(
            [sys.executable, "-I", "-c", probe_script],
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"},
            timeout=60,
        )
        self.assertNotEqual(probe_res.returncode, 0)
        self.assertIn("OperationalError", probe_res.stderr)
        self.assertIn("12 columns but 11 values were supplied", probe_res.stderr)


if __name__ == "__main__":
    unittest.main()
