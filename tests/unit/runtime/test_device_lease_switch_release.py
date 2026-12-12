"""D4c switch-release gate, drain, hold limit, drill, and barrier cleanup tests."""

from contextlib import closing
import fcntl
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
from broker import Broker, DeviceRegistry, process_identity
from compose import FileGuard, compose
from daemon import BrokerServer, ControlServer
from device_lease.transport import rpc
from registry import AdmissionSnapshot

SWITCH_RELEASE_BIN = ROOT / "tools/device-lease/switch-release"


def _write_file(path: Path, content: str, mode: int = 0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _make_release(
    root: Path, name: str, *, revision: str | None = None, barrier: bool = True
) -> Path:
    rel = root / "releases" / name
    tool_dir = rel / "tools/device-lease"
    pkg_dir = rel / "device_lease"
    tool_dir.mkdir(parents=True, exist_ok=True)
    pkg_dir.mkdir(parents=True, exist_ok=True)
    cli = tool_dir / "device-lease"
    # Stub device-lease executable: records whether this release supports maintenance barrier.
    cli.write_text(
        f"#!/usr/bin/env python3\n# SUPPORTS_BARRIER={'1' if barrier else '0'}\nprint('stub')\n",
        encoding="utf-8",
    )
    os.chmod(cli, 0o755)
    (tool_dir / "broker.py").write_text(f"VERSION = {name!r}\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "claims.py").write_text(f"CLAIMS_VERSION = {name!r}\n", encoding="utf-8")
    rev_file = rel / "REVISION"
    rev_file.write_text((revision or name) + "\n", encoding="utf-8")
    sums = []
    for rel_path in (
        Path("REVISION"),
        Path("device_lease/__init__.py"),
        Path("device_lease/claims.py"),
        Path("tools/device-lease/broker.py"),
        Path("tools/device-lease/device-lease"),
    ):
        digest = hashlib.sha256((rel / rel_path).read_bytes()).hexdigest()
        sums.append(f"{digest}  ./{rel_path.as_posix()}")
    (rel / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return rel


def _write_units(
    systemd_dir: Path, release_dir: Path, state_dir: Path, comp_path: Path, reg_path: Path
):
    systemd_dir.mkdir(parents=True, exist_ok=True)
    _write_file(
        systemd_dir / "artemis-device-lease.service",
        "[Unit]\nDescription=test broker\n\n[Service]\nType=simple\n"
        f"ExecStart={release_dir}/tools/device-lease/device-lease serve "
        f"--state-dir {state_dir} --registry {reg_path} --composition {comp_path}\n",
    )
    _write_file(
        systemd_dir / "artemis-device-lease-refresh.service",
        "[Unit]\nDescription=test refresh\n\n[Service]\nType=oneshot\n"
        f"ExecStart={release_dir}/tools/device-lease/device-lease refresh "
        f"--composition {comp_path} --registry {reg_path} --state-dir {state_dir}\n",
    )
    _write_file(
        systemd_dir / "artemis-device-lease-refresh.timer",
        "[Unit]\nDescription=test timer\n\n[Timer]\nOnActiveSec=1\n",
    )


def _write_stub_broker_script(path: Path):
    script = """#!/usr/bin/env python3
import fcntl
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import sys
import threading

guard_path = Path(sys.argv[1])
broker_sock = Path(sys.argv[2])
control_sock = Path(sys.argv[3])
db_path = Path(sys.argv[4])
supports_barrier = sys.argv[5] == "1"

# Mirror ClaimLedger.__init__: block on claims.guard before binding sockets.
fd = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    fcntl.flock(fd, fcntl.LOCK_UN)
finally:
    os.close(fd)

for sock in (broker_sock, control_sock):
    sock.unlink(missing_ok=True)

class BrokerHandler(socketserver.StreamRequestHandler):
    def handle(self):
        req = json.loads(self.rfile.readline())
        if req.get("op") == "inventory":
            resp = {"devices": []}
        else:
            resp = {"code": "invalid_request"}
        self.wfile.write(json.dumps(resp).encode() + b"\\n")

class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        req = json.loads(self.rfile.readline())
        if req.get("op") != "maintenance" or not supports_barrier:
            resp = {"code": "invalid_request"}
        else:
            args = req.get("args", {})
            action = args.get("action")
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                if action == "status":
                    row = conn.execute(
                        "SELECT active, updated_at, reason FROM broker_maintenance WHERE singleton=1"
                    ).fetchone()
                    resp = (
                        {"active": False, "updated_at": None, "reason": None}
                        if row is None
                        else {"active": bool(row["active"]), "updated_at": row["updated_at"], "reason": row["reason"]}
                    )
                elif action == "begin":
                    conn.execute(
                        "INSERT INTO broker_maintenance VALUES (1,1,0,?,?) "
                        "ON CONFLICT(singleton) DO UPDATE SET active=1, reason=excluded.reason, owner=excluded.owner",
                        (args.get("reason"), args.get("owner")),
                    )
                    resp = {"active": True, "updated_at": 0, "reason": args.get("reason"), "owner": args.get("owner")}
                elif action == "end":
                    row = conn.execute("SELECT active, owner FROM broker_maintenance WHERE singleton=1").fetchone()
                    if row and row["active"] and args.get("owner") != row["owner"]:
                        resp = {"code": "maintenance_not_yours"}
                    else:
                        conn.execute("UPDATE broker_maintenance SET active=0, reason=NULL, owner=NULL WHERE singleton=1")
                        resp = {"active": False, "updated_at": 0, "reason": None}
                else:
                    resp = {"code": "invalid_request"}
        self.wfile.write(json.dumps(resp).encode() + b"\\n")

class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

s1 = UnixServer(str(broker_sock), BrokerHandler)
s2 = UnixServer(str(control_sock), ControlHandler)
t1 = threading.Thread(target=s1.serve_forever, daemon=True)
t2 = threading.Thread(target=s2.serve_forever, daemon=True)
t1.start()
t2.start()
t1.join()
"""
    _write_file(path, script, mode=0o755)


def _write_fake_systemctl(
    path: Path,
    *,
    systemd_dir: Path,
    guard_path: Path,
    log_path: Path,
    pid_file: Path,
    stub_broker: Path,
    broker_sock: Path,
    control_sock: Path,
    db_path: Path,
    extra_python: str = "",
):
    script = f"""#!/usr/bin/env python3
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

SYSTEMD_DIR = Path({str(systemd_dir)!r})
GUARD_PATH = Path({str(guard_path)!r})
LOG_PATH = Path({str(log_path)!r})
PID_FILE = Path({str(pid_file)!r})
STUB_BROKER = Path({str(stub_broker)!r})
BROKER_SOCK = Path({str(broker_sock)!r})
CONTROL_SOCK = Path({str(control_sock)!r})
DB_PATH = Path({str(db_path)!r})

def effective_exec_start(unit_name: str) -> str | None:
    exec_start = None
    base = SYSTEMD_DIR / unit_name
    if base.is_file():
        for line in base.read_text(encoding="utf-8").splitlines():
            if line.startswith("ExecStart="):
                val = line.split("=", 1)[1].strip()
                exec_start = val or None
    dropin_dir = SYSTEMD_DIR / f"{{unit_name}}.d"
    if dropin_dir.is_dir():
        for conf in sorted(dropin_dir.glob("*.conf")):
            for line in conf.read_text(encoding="utf-8").splitlines():
                if line.startswith("ExecStart="):
                    val = line.split("=", 1)[1].strip()
                    exec_start = val or None
    return exec_start

def guard_locked() -> bool:
    if not GUARD_PATH.exists():
        return False
    fd = os.open(GUARD_PATH, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)

args = sys.argv[1:]
if args and args[0] == "--user":
    args = args[1:]
cmd = args[0] if args else ""

entry = {{
    "args": args,
    "guard_locked": guard_locked(),
    "broker_exec": effective_exec_start("artemis-device-lease.service"),
    "refresh_exec": effective_exec_start("artemis-device-lease-refresh.service"),
    "ts": time.time(),
}}
with LOG_PATH.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

{extra_python}

if cmd == "start":
    exec_line = entry["broker_exec"] or ""
    cli_path = Path(exec_line.split()[0]) if exec_line else None
    supports_barrier = "1" if (cli_path and cli_path.is_file() and "SUPPORTS_BARRIER=1" in cli_path.read_text(encoding="utf-8")) else "0"
    with open(GUARD_PATH.parent / "stub.err", "a", encoding="utf-8") as err_fh:
        proc = subprocess.Popen(
            [sys.executable, str(STUB_BROKER), str(GUARD_PATH), str(BROKER_SOCK), str(CONTROL_SOCK), str(DB_PATH), supports_barrier],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            close_fds=True,
        )
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
elif cmd == "stop":
    if PID_FILE.is_file():
        try:
            os.kill(int(PID_FILE.read_text().strip()), signal.SIGKILL)
        except OSError:
            pass
    BROKER_SOCK.unlink(missing_ok=True)
    CONTROL_SOCK.unlink(missing_ok=True)
elif cmd == "show":
    pid = int(PID_FILE.read_text().strip()) if PID_FILE.is_file() else 0
    print(f"ActiveState=active\\nMainPID={{pid}}")
"""
    _write_file(path, script, mode=0o755)


def _acquire_worker(
    db_path: str,
    reg_path: str,
    guard_path: str,
    admitted_path: str,
    done_flag: str,
    result_path: str,
):
    reg = DeviceRegistry.load(Path(reg_path))
    guard = FileGuard(guard_path)
    admitted = json.loads(Path(admitted_path).read_text(encoding="utf-8"))
    endpoints = {d["device_id"]: d["endpoint"] for d in admitted["devices"]}
    grants = {d["device_id"]: d["grant"] for d in admitted["devices"]}
    broker = Broker(
        Path(db_path),
        reg,
        admitted=endpoints,
        admission_snapshot=lambda: AdmissionSnapshot(endpoints, grants),
        admission_sources={"artemis": list, "android": list},
        admission_guard=guard,
    )
    try:
        res = broker.acquire(
            principal="agent-a",
            run_id="run-1",
            purpose="test",
            pool="rig",
            agent_id="agent-a",
            issue_id="CHE-12526",
            binding=process_identity(os.getpid()),
            idempotency_key="idem-acquire-1",
        )
    except Exception as exc:
        res = {"error": type(exc).__name__, "code": getattr(exc, "code", str(exc))}
    Path(result_path).write_text(json.dumps(res), encoding="utf-8")
    Path(done_flag).write_text("done", encoding="utf-8")


def _claim_worker(
    db_path: str,
    reg_path: str,
    guard_path: str,
    lock_dir: str,
    done_flag: str,
    result_path: str,
):
    from device_lease.claims import ClaimLedger

    reg = DeviceRegistry.load(Path(reg_path))
    guard = FileGuard(guard_path)
    ledger = ClaimLedger(Path(db_path), guard, reg, lock_dir, max_age=300, initialize=False)
    cid = ledger.claim(
        "rig-02", owner="refresh-writer", run_id="run-refresh", reference="CHE-12526"
    )
    Path(result_path).write_text(json.dumps({"claim_id": cid}), encoding="utf-8")
    Path(done_flag).write_text("done", encoding="utf-8")


class SwitchReleaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.systemd_dir = self.root / "systemd"
        self.guard_path = self.root / "claims.guard"
        self.guard_path.touch()
        os.chmod(self.guard_path, 0o600)
        self.db_path = self.state_dir / "leases.sqlite3"
        self.reg_path = self.root / "registry.json"
        self.admitted_path = self.root / "admitted.json"
        self.locks_dir = self.root / "locks"
        self.locks_dir.mkdir(mode=0o700)
        self.control_dir = self.state_dir / "leader"
        self.control_dir.mkdir(mode=0o700)
        self.control_sock = self.control_dir / "control.sock"
        self.broker_sock = self.state_dir / "broker.sock"
        self.comp_path = self.root / "composition.json"
        self.log_path = self.root / "systemctl.jsonl"
        self.pid_file = self.root / "broker.pid"
        self.switch_log = self.state_dir / "switch-release.log"
        self.stub_broker = self.root / "stub_broker.py"
        _write_stub_broker_script(self.stub_broker)

        _write_file(
            self.reg_path,
            json.dumps(
                [
                    {
                        "device_id": "rig-01",
                        "aliases": ["rig-01"],
                        "pool": "rig",
                        "kind": "physical",
                        "model": "Pixel",
                        "api": 35,
                        "restricted": False,
                        "identity_confirmed": True,
                    },
                    {
                        "device_id": "rig-02",
                        "aliases": ["rig-02"],
                        "pool": "rig",
                        "kind": "physical",
                        "model": "Pixel",
                        "api": 35,
                        "restricted": False,
                        "identity_confirmed": True,
                    },
                ]
            ),
        )
        now = time.time()
        _write_file(
            self.admitted_path,
            json.dumps(
                {
                    "generation": 1,
                    "devices": [
                        {
                            "device_id": "rig-01",
                            "endpoint": "rig-01",
                            "state": "device",
                            "observed_at": now,
                            "grant": {
                                "reference": "CHE-9610",
                                "observed_at": now,
                                "expires_at": now + 3600,
                            },
                        }
                    ],
                }
            ),
        )
        _write_file(
            self.comp_path,
            json.dumps(
                {
                    "admitted": {"path": str(self.admitted_path), "max_age_seconds": 300},
                    "artemis_locks_dir": str(self.locks_dir),
                    "android_claims": {"source": "ledger", "max_age_seconds": 300},
                    "guard_path": str(self.guard_path),
                    "recovery": {
                        "adapter": "owned",
                        "owner": "8b5fe946-257a-460d-b5ea-53d9b85ad96f",
                        "ops_issue": "CHE-5042",
                    },
                    "leader_control_socket": str(self.control_sock),
                    "leader_id": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                }
            ),
        )
        self.old_release = _make_release(
            self.root, "old_3db7d90b", revision="3db7d90b", barrier=False
        )
        self.new_release = _make_release(
            self.root, "new_release", revision="deadbeef", barrier=True
        )
        _write_units(
            self.systemd_dir, self.old_release, self.state_dir, self.comp_path, self.reg_path
        )
        self.systemctl = self.root / "systemctl"
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
        )

        # Initialize broker DB and ClaimLedger census.
        reg = DeviceRegistry.load(self.reg_path)
        composed = compose(self.comp_path, reg, db_path=self.db_path)
        broker = Broker(self.db_path, reg, **composed["broker"])
        broker.ensure_schema()
        composed["ledger"].census(
            generation=1,
            observed_at=time.time(),
            complete=True,
            writers=["android", "artemis"],
            claims=[],
        )

    def tearDown(self):
        if self.pid_file.is_file():
            try:
                os.kill(int(self.pid_file.read_text().strip()), 9)
            except OSError:
                pass
        self.tmp.cleanup()

    def _start_initial_stub(self, *, barrier: bool = False):
        proc = subprocess.Popen(
            [
                sys.executable,
                str(self.stub_broker),
                str(self.guard_path),
                str(self.broker_sock),
                str(self.control_sock),
                str(self.db_path),
                "1" if barrier else "0",
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        self.pid_file.write_text(str(proc.pid), encoding="utf-8")
        deadline = time.time() + 5
        while (
            not (self.broker_sock.exists() and self.control_sock.exists())
            and time.time() < deadline
        ):
            time.sleep(0.02)
        self.assertTrue(self.control_sock.exists(), "stub broker did not bind control socket")

    def _base_cmd(self, target: Path, *extra: str) -> list[str]:
        return [
            str(SWITCH_RELEASE_BIN),
            str(target),
            "--state-dir",
            str(self.state_dir),
            "--composition",
            str(self.comp_path),
            "--systemd-dir",
            str(self.systemd_dir),
            "--switch-log",
            str(self.switch_log),
            "--systemctl-bin",
            str(self.systemctl),
            "--settle-seconds",
            "0.05",
            "--startup-timeout",
            "20.0",
            *extra,
        ]

    def test_1_guard_blocks_concurrent_acquire_and_refresh_until_released(self):
        self._start_initial_stub(barrier=False)
        gate = self.root / "allow_finish.flag"
        entered = self.root / "in_start.flag"
        extra = f"""
if cmd == "start":
    Path({str(entered)!r}).write_text("in_start", encoding="utf-8")
    deadline = time.time() + 10
    while not Path({str(gate)!r}).exists() and time.time() < deadline:
        time.sleep(0.02)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        proc = subprocess.Popen(
            self._base_cmd(self.new_release, "--hold-limit", "15"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 5
            while not entered.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(entered.exists(), "switch-release did not reach systemctl start")

            acq_done = self.root / "acq.done"
            acq_res = self.root / "acq.json"
            clm_done = self.root / "clm.done"
            clm_res = self.root / "clm.json"
            ctx = multiprocessing.get_context("spawn")
            p_acq = ctx.Process(
                target=_acquire_worker,
                args=(
                    str(self.db_path),
                    str(self.reg_path),
                    str(self.guard_path),
                    str(self.admitted_path),
                    str(acq_done),
                    str(acq_res),
                ),
            )
            p_clm = ctx.Process(
                target=_claim_worker,
                args=(
                    str(self.db_path),
                    str(self.reg_path),
                    str(self.guard_path),
                    str(self.locks_dir),
                    str(clm_done),
                    str(clm_res),
                ),
            )
            p_acq.start()
            p_clm.start()
            try:
                time.sleep(0.35)
                self.assertTrue(p_acq.is_alive(), "acquire should block while guard is held")
                self.assertTrue(
                    p_clm.is_alive(), "refresh/claim write should block while guard is held"
                )
                self.assertFalse(acq_done.exists())
                self.assertFalse(clm_done.exists())
                with closing(
                    sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)
                ) as conn:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM broker_groups").fetchone()[0], 0
                    )
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM android_claims").fetchone()[0], 0
                    )

                gate.write_text("go", encoding="utf-8")
                out, err = proc.communicate(timeout=45)
                self.assertEqual(proc.returncode, 0, msg=f"stdout={out}\nstderr={err}")
                p_acq.join(timeout=15)
                p_clm.join(timeout=15)
                self.assertEqual(p_acq.exitcode, 0)
                self.assertEqual(p_clm.exitcode, 0)
                self.assertTrue(acq_done.exists())
                self.assertTrue(clm_done.exists())
                self.assertEqual(
                    json.loads(acq_res.read_text(encoding="utf-8")).get("state"), "active"
                )
                self.assertIn("claim_id", json.loads(clm_res.read_text(encoding="utf-8")))
            finally:
                for p in (p_acq, p_clm):
                    if p.is_alive():
                        p.terminate()
                        p.join(timeout=2)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.communicate(timeout=2)

    def test_2_active_group_at_step4_releases_guard_retries_and_stops_at_limit(self):
        self._start_initial_stub(barrier=False)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO broker_groups VALUES "
                "('lease-active','agent','run','test',1,9999999999,300,9999999999,'active',NULL,NULL)"
            )
        unlocked_observations = []
        stop_obs = threading.Event()

        def observer():
            while not stop_obs.is_set():
                fd = os.open(self.guard_path, os.O_RDWR)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        unlocked_observations.append(time.time())
                finally:
                    os.close(fd)
                time.sleep(0.01)

        t = threading.Thread(target=observer, daemon=True)
        t.start()
        try:
            res = subprocess.run(
                self._base_cmd(
                    self.new_release,
                    "--drain-timeout",
                    "0.35",
                    "--drain-retry-interval",
                    "0.05",
                    "--guard-timeout",
                    "0.2",
                ),
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            stop_obs.set()
            t.join(timeout=2)

        self.assertNotEqual(res.returncode, 0)
        self.assertGreaterEqual(len(unlocked_observations), 2)
        self.assertFalse(self.log_path.exists(), "systemctl must not run on drain failure")
        self.assertFalse(
            (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").exists()
        )

    def test_2b_active_group_drains_on_retry_and_succeeds(self):
        self._start_initial_stub(barrier=False)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO broker_groups VALUES "
                "('lease-active','agent','run','test',1,9999999999,300,9999999999,'active',NULL,NULL)"
            )

        def drain_once_unlocked():
            time.sleep(0.12)
            fd = os.open(self.guard_path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute(
                        "UPDATE broker_groups SET state='released' WHERE lease_id='lease-active'"
                    )
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        t = threading.Thread(target=drain_once_unlocked, daemon=True)
        t.start()
        res = subprocess.run(
            self._base_cmd(
                self.new_release,
                "--drain-timeout",
                "3.0",
                "--drain-retry-interval",
                "0.05",
                "--guard-timeout",
                "1.0",
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        t.join(timeout=2)
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        conf = (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn(str(self.new_release), conf)

    def test_emergency_rollback_skips_barrier_when_control_unreachable(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        # No control.sock running (simulates crashed new broker); emergency rollback proceeds.
        res = subprocess.run(
            self._base_cmd(self.old_release, "--emergency-rollback"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        conf = (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn(str(self.old_release), conf)

    def test_3_guard_timeout_stops_with_no_unit_change(self):
        self._start_initial_stub(barrier=False)
        fd = os.open(self.guard_path, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            res = subprocess.run(
                self._base_cmd(self.new_release, "--guard-timeout", "0.2"),
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self.log_path.exists(), "systemctl must not run on guard timeout")
        self.assertFalse(
            (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").exists()
        )

    def test_4_hold_limit_reached_points_units_back_then_releases_guard(self):
        self._start_initial_stub(barrier=False)
        res = subprocess.run(
            self._base_cmd(
                self.new_release,
                "--hold-limit",
                "1.0",
                "--settle-seconds",
                "2.5",
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertGreaterEqual(len(starts), 2)
        self.assertIn(str(self.new_release), starts[0]["broker_exec"])
        self.assertIn(str(self.old_release), starts[-1]["broker_exec"])
        self.assertIn(str(self.old_release), starts[-1]["refresh_exec"])
        self.assertTrue(
            starts[-1]["guard_locked"], "guard must still be held during rollback start"
        )

        # After exit, guard is released.
        fd = os.open(self.guard_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_5_sha256sums_mismatch_stops_with_no_change(self):
        self._start_initial_stub(barrier=False)
        (self.new_release / "REVISION").write_text("tampered\n", encoding="utf-8")
        res = subprocess.run(
            self._base_cmd(self.new_release),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self.log_path.exists())
        self.assertFalse(
            (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").exists()
        )

    def test_6_drill_holds_guard_first_stop_to_last_start_blocks_acquire(self):
        # Currently running new_release; drill back to old_release and forward to new_release.
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        acq_done = self.root / "drill_acq.done"
        acq_res = self.root / "drill_acq.json"
        probe_started = self.root / "drill_probe_started.flag"
        extra = f"""
if cmd == "start" and not Path({str(probe_started)!r}).exists():
    # First start (switched back to old_release): launch an acquire in another process.
    Path({str(probe_started)!r}).write_text("1", encoding="utf-8")
    acq_proc = subprocess.Popen(
        [
            {sys.executable!r},
            "-c",
            "import sys; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / "tools/device-lease")!r}); "
            "from tests.unit.runtime.test_device_lease_switch_release import _acquire_worker; "
            "_acquire_worker({str(self.db_path)!r}, {str(self.reg_path)!r}, {str(self.guard_path)!r}, "
            "{str(self.admitted_path)!r}, {str(acq_done)!r}, {str(acq_res)!r})",
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    time.sleep(0.35)
    import sqlite3
    with sqlite3.connect({self.db_path.resolve().as_uri() + "?mode=ro"!r}, uri=True) as conn:
        count = conn.execute("SELECT COUNT(*) FROM broker_groups").fetchone()[0]
    Path({str(self.root / "mid_drill_state.json")!r}).write_text(
        json.dumps({{
            "count": count,
            "acq_alive": acq_proc.poll() is None,
            "acq_done": Path({str(acq_done)!r}).exists(),
        }}),
        encoding="utf-8",
    )
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(self.old_release, "--drill", "--hold-limit", "15"),
            capture_output=True,
            text=True,
            timeout=45,
        )
        stub_err = (
            (self.root / "stub.err").read_text(encoding="utf-8")
            if (self.root / "stub.err").is_file()
            else ""
        )
        self.assertEqual(
            res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}\nstub_err={stub_err}"
        )
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertEqual(len(starts), 2)
        self.assertIn(str(self.old_release), starts[0]["broker_exec"])
        self.assertIn(str(self.new_release), starts[1]["broker_exec"])
        for ev in events:
            if ev["args"][0] in {"stop", "daemon-reload", "start"}:
                self.assertTrue(ev["guard_locked"], f"guard not held during {ev}")

        mid = json.loads((self.root / "mid_drill_state.json").read_text(encoding="utf-8"))
        self.assertEqual(mid["count"], 0)
        self.assertTrue(mid["acq_alive"], "acquire worker should block on guard mid-drill")
        self.assertFalse(mid["acq_done"], "acquire worker must not finish mid-drill")
        deadline = time.time() + 15
        while not acq_done.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(acq_done.exists())
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(status["active"], msg=status)
        switch_entries = [
            json.loads(line) for line in self.switch_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertGreaterEqual(len(switch_entries), 2)

    def test_7_maintenance_begin_cleared_when_guard_or_validation_fails(self):
        reg = DeviceRegistry.load(self.reg_path)
        composed = compose(self.comp_path, reg, db_path=self.db_path)
        broker_kwargs = dict(composed["broker"])
        broker_kwargs["snapshot_io"] = None
        broker_kwargs["admitted"] = {"rig-01": "rig-01"}
        broker_kwargs["recovery_io"] = SimpleNamespace(
            fence=lambda _g, timeout=1: True,
            undo=lambda _g, _c, timeout=1: True,
        )
        broker = Broker(self.db_path, reg, **broker_kwargs)
        with BrokerServer(self.state_dir, broker) as server:
            control = ControlServer(self.control_sock, broker)
            t_broker = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            t_ctrl = threading.Thread(target=control.serve_forever, daemon=True)
            t_broker.start()
            t_ctrl.start()
            try:
                # 7a: guard times out after maintenance begin -> maintenance end runs -> acquire works.
                fd = os.open(self.guard_path, os.O_RDWR)
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    res_guard = subprocess.run(
                        self._base_cmd(self.new_release, "--guard-timeout", "0.2"),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                self.assertNotEqual(res_guard.returncode, 0)
                status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
                self.assertFalse(status["active"], msg=status)

                acq = rpc(
                    self.broker_sock,
                    {
                        "op": "acquire",
                        "args": {
                            "principal": "agent-a",
                            "run_id": "run-after-guard-fail",
                            "purpose": "test",
                            "pool": "rig",
                            "agent_id": "agent-a",
                            "issue_id": "CHE-12526",
                            "binding": process_identity(os.getpid()),
                            "idempotency_key": "idem-after-guard-fail",
                        },
                    },
                )
                self.assertEqual(acq.get("state"), "active", msg=acq)
                rel = rpc(
                    self.broker_sock,
                    {
                        "op": "release",
                        "args": {
                            "principal": "agent-a",
                            "run_id": "run-after-guard-fail",
                            "lease_id": acq["lease_id"],
                        },
                    },
                )
                self.assertIn(rel.get("state"), {"fencing", "cleaning", "verifying", "released"})
                st: dict[str, object] = {}
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    st = rpc(
                        self.broker_sock,
                        {
                            "op": "status",
                            "args": {
                                "lease_id": acq["lease_id"],
                                "principal": "agent-a",
                                "run_id": "run-after-guard-fail",
                            },
                        },
                    )
                    if st.get("state") in {"verifying", "released"}:
                        break
                    time.sleep(0.02)
                self.assertIn(st.get("state"), {"verifying", "released"}, msg=st)
                if st.get("state") == "verifying":
                    ver = rpc(
                        self.control_sock,
                        {
                            "op": "verify-release",
                            "args": {
                                "lease_id": acq["lease_id"],
                                "verifier": composed["broker"]["leader_id"],
                                "evidence": "clean",
                                "passed": True,
                            },
                        },
                    )
                    self.assertEqual(ver.get("state"), "released", msg=ver)

                # 7b: unit validation fails after maintenance begin -> maintenance end runs -> acquire works.
                (self.systemd_dir / "artemis-device-lease-refresh.service").unlink()
                res_val = subprocess.run(
                    self._base_cmd(self.new_release, "--guard-timeout", "1.0"),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(res_val.returncode, 0)
                status2 = rpc(
                    self.control_sock, {"op": "maintenance", "args": {"action": "status"}}
                )
                self.assertFalse(status2["active"], msg=status2)

                acq2 = rpc(
                    self.broker_sock,
                    {
                        "op": "acquire",
                        "args": {
                            "principal": "agent-a",
                            "run_id": "run-after-val-fail",
                            "purpose": "test",
                            "pool": "rig",
                            "agent_id": "agent-a",
                            "issue_id": "CHE-12526",
                            "binding": process_identity(os.getpid()),
                            "idempotency_key": "idem-after-val-fail",
                        },
                    },
                )
                self.assertEqual(acq2.get("state"), "active", msg=acq2)
            finally:
                control.shutdown()
                control.server_close()
                server.shutdown()

    def test_startup_failure_rollback_reacquires_guard_and_blocks_competing_writer(self):
        # Start with barrier-capable release so rollback restores barrier-capable release.
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        bad_release = _make_release(self.root, "bad_release", revision="bad00001", barrier=True)
        clm_done = self.root / "rb_clm.done"
        clm_res = self.root / "rb_clm.json"
        mid_rb_file = self.root / "mid_rollback_claim.json"
        bad_started = self.root / "bad_started.flag"
        rb_checked = self.root / "rb_checked.flag"
        bad_stub = self.root / "bad_stub_broker.py"
        bad_stub_code = self.stub_broker.read_text(encoding="utf-8").replace(
            'elif action == "end":',
            'elif action == "end":\n                    resp = {"code": "end_failed"}\n                elif False:',
        )
        _write_file(bad_stub, bad_stub_code, mode=0o755)
        extra = f"""
if cmd == "start" and {str(bad_release)!r} in (entry["broker_exec"] or "") and not Path({str(bad_started)!r}).exists():
    # First start (bad_release): passes step 6 & startup checks, then fails maintenance end
    # AFTER step 7 has released claims.guard.
    Path({str(bad_started)!r}).write_text("1", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str({str(bad_stub)!r}), str(GUARD_PATH), str(BROKER_SOCK), str(CONTROL_SOCK), str(DB_PATH), "1"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    sys.exit(0)
if cmd == "start" and {str(self.new_release)!r} in (entry["broker_exec"] or "") and Path({str(bad_started)!r}).exists() and not Path({str(rb_checked)!r}).exists():
    # Rollback start: launch competing writer while rollback holds claims.guard.
    Path({str(rb_checked)!r}).write_text("1", encoding="utf-8")
    clm_proc = subprocess.Popen(
        [
            {sys.executable!r},
            "-c",
            "import sys; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / "tools/device-lease")!r}); "
            "from tests.unit.runtime.test_device_lease_switch_release import _claim_worker; "
            "_claim_worker({str(self.db_path)!r}, {str(self.reg_path)!r}, {str(self.guard_path)!r}, "
            "{str(self.locks_dir)!r}, {str(clm_done)!r}, {str(clm_res)!r})",
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    time.sleep(0.35)
    Path({str(mid_rb_file)!r}).write_text(
        json.dumps({{"clm_alive": clm_proc.poll() is None, "clm_done": Path({str(clm_done)!r}).exists()}}),
        encoding="utf-8",
    )
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(bad_release, "--hold-limit", "15"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        # Second round of stop/daemon-reload/start is rollback; every step must hold claims.guard.
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertEqual(len(starts), 2, msg=events)
        self.assertIn(str(self.new_release), starts[1]["broker_exec"])
        for ev in events[3:]:
            self.assertTrue(ev["guard_locked"], f"rollback systemctl ran without guard: {ev}")
        mid = json.loads(mid_rb_file.read_text(encoding="utf-8"))
        self.assertTrue(mid["clm_alive"], "competing writer did not block during rollback")
        self.assertFalse(mid["clm_done"], "competing writer finished during rollback")
        deadline = time.time() + 15
        while not clm_done.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(
            clm_done.exists(), "competing writer should finish after rollback releases guard"
        )
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(status["active"], msg=status)

    def test_startup_failure_rollback_fresh_drain_aborts_if_active_group_appears(self):
        self._start_initial_stub(barrier=False)
        bad_release = _make_release(self.root, "bad_release_2", revision="bad00002", barrier=False)
        bad_started = self.root / "bad2_started.flag"
        ready_flag = self.root / "injector_ready.flag"
        injected_flag = self.root / "injected.flag"
        inject_code = (
            "import fcntl, os, sqlite3, pathlib; "
            f"fd = os.open({str(self.guard_path)!r}, os.O_RDWR); "
            f"pathlib.Path({str(ready_flag)!r}).write_text('1', encoding='utf-8'); "
            "fcntl.flock(fd, fcntl.LOCK_EX); "
            f"conn = sqlite3.connect({str(self.db_path)!r}); "
            "conn.execute(\"INSERT INTO broker_groups VALUES ('lease-race','agent','run','test',1,9999999999,300,9999999999,'active',NULL,NULL)\"); "
            "conn.commit(); conn.close(); "
            f"pathlib.Path({str(injected_flag)!r}).write_text('1', encoding='utf-8'); "
            "fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)"
        )
        extra = f"""
if cmd == "start" and {str(bad_release)!r} in (entry["broker_exec"] or "") and not Path({str(bad_started)!r}).exists():
    Path({str(bad_started)!r}).write_text("1", encoding="utf-8")
    proc = subprocess.Popen(
        [{sys.executable!r}, "-c", "import time; time.sleep(5)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    with open({str(self.root / "inject.err")!r}, "w", encoding="utf-8") as inj_err:
        subprocess.Popen(
            [{sys.executable!r}, "-c", {inject_code!r}],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=inj_err,
            close_fds=True,
        )
    deadline = time.time() + 5.0
    while not Path({str(ready_flag)!r}).exists() and time.time() < deadline:
        time.sleep(0.01)
    assert Path({str(ready_flag)!r}).exists(), "injector never became ready"
    time.sleep(0.05)
    sys.exit(0)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(
                bad_release,
                "--skip-maintenance",
                "--startup-timeout",
                "1.5",
                "--drain-timeout",
                "0.25",
                "--drain-retry-interval",
                "0.05",
                "--guard-timeout",
                "2.0",
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        inj_err_text = (
            (self.root / "inject.err").read_text(encoding="utf-8")
            if (self.root / "inject.err").is_file()
            else ""
        )
        self.assertTrue(
            injected_flag.exists(),
            f"injector did not insert active group; err={inj_err_text!r} stderr={res.stderr!r}",
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("rollback aborted", res.stderr)
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        # Must not stop/start units during aborted rollback.
        self.assertEqual(len([e for e in events if e["args"][0] == "start"]), 1)

    def test_daemon_reload_timeout_rolls_back_under_guard_and_clears_barrier(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel", revision="target01", barrier=True)
        reload_hung = self.root / "reload_hung.flag"
        clm_done = self.root / "to_clm.done"
        clm_res = self.root / "to_clm.json"
        mid_rb_file = self.root / "mid_to_rb.json"
        rb_checked = self.root / "to_rb_checked.flag"
        extra = f"""
if cmd == "daemon-reload" and not Path({str(reload_hung)!r}).exists():
    Path({str(reload_hung)!r}).write_text("1", encoding="utf-8")
    time.sleep(2.2)
    sys.exit(0)
if cmd == "start" and {str(self.new_release)!r} in (entry["broker_exec"] or "") and Path({str(reload_hung)!r}).exists() and not Path({str(rb_checked)!r}).exists():
    Path({str(rb_checked)!r}).write_text("1", encoding="utf-8")
    clm_proc = subprocess.Popen(
        [
            {sys.executable!r},
            "-c",
            "import sys; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / "tools/device-lease")!r}); "
            "from tests.unit.runtime.test_device_lease_switch_release import _claim_worker; "
            "_claim_worker({str(self.db_path)!r}, {str(self.reg_path)!r}, {str(self.guard_path)!r}, "
            "{str(self.locks_dir)!r}, {str(clm_done)!r}, {str(clm_res)!r})",
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    time.sleep(0.25)
    Path({str(mid_rb_file)!r}).write_text(
        json.dumps({{"clm_alive": clm_proc.poll() is None, "clm_done": Path({str(clm_done)!r}).exists()}}),
        encoding="utf-8",
    )
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(target, "--systemctl-timeout", "1.5", "--hold-limit", "15"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(
            (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").exists()
        )
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertEqual(len(starts), 1)
        self.assertIn(str(self.new_release), starts[0]["broker_exec"])
        self.assertTrue(all(e["guard_locked"] for e in events))
        mid = json.loads(mid_rb_file.read_text(encoding="utf-8"))
        self.assertTrue(mid["clm_alive"])
        self.assertFalse(mid["clm_done"])
        deadline = time.time() + 15
        while not clm_done.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(clm_done.exists())
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(status["active"], msg=status)

    def test_partial_stop_failure_restarts_previous_release_under_guard_and_clears_barrier(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel_2", revision="target02", barrier=True)
        stop_failed = self.root / "stop_failed.flag"
        extra = f"""
if cmd == "stop" and not Path({str(stop_failed)!r}).exists():
    Path({str(stop_failed)!r}).write_text("1", encoding="utf-8")
    # Simulate partial stop: broker killed, then second unit stop fails.
    if PID_FILE.is_file():
        try:
            os.kill(int(PID_FILE.read_text().strip()), signal.SIGKILL)
        except OSError:
            pass
    BROKER_SOCK.unlink(missing_ok=True)
    CONTROL_SOCK.unlink(missing_ok=True)
    print("failed to stop refresh timer", file=sys.stderr)
    sys.exit(1)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(target, "--hold-limit", "15"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertEqual(len(starts), 1)
        self.assertIn(str(self.new_release), starts[0]["broker_exec"])
        self.assertTrue(starts[0]["guard_locked"])
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(status["active"], msg=status)

    def test_switch_log_oserror_rolls_back_under_guard_and_clears_barrier(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel_3", revision="target03", barrier=True)
        bad_log_dir = self.root / "log_is_a_dir"
        bad_log_dir.mkdir()
        cmd = self._base_cmd(target, "--hold-limit", "15")
        idx = cmd.index("--switch-log")
        cmd[idx + 1] = str(bad_log_dir)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(
            (self.systemd_dir / "artemis-device-lease.service.d/50-release.conf").exists()
        )
        events = [
            json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()
        ]
        starts = [e for e in events if e["args"][0] == "start"]
        self.assertEqual(len(starts), 2)
        self.assertIn(str(self.new_release), starts[1]["broker_exec"])
        self.assertTrue(starts[1]["guard_locked"])
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertFalse(status["active"], msg=status)

    def test_rollback_start_failure_keeps_barrier_active(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel_4", revision="target04", barrier=True)
        extra = """
if cmd == "start":
    print("unit start failed", file=sys.stderr)
    sys.exit(1)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        res = subprocess.run(
            self._base_cmd(target, "--hold-limit", "15"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        # Barrier must stay active because rollback failed to restart previous release.
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT active FROM broker_maintenance WHERE singleton=1").fetchone()
            self.assertEqual(row[0], 1)

    def test_rollback_stop_failure_leaves_new_broker_alive_and_keeps_barrier_active(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel_rbstop", revision="targetrb1", barrier=True)
        bad_log_dir = self.root / "rb_stop_log_dir"
        bad_log_dir.mkdir()
        first_stop_done = self.root / "first_stop_done.flag"
        extra = f"""
if cmd == "stop":
    if not Path({str(first_stop_done)!r}).exists():
        Path({str(first_stop_done)!r}).write_text("1", encoding="utf-8")
    else:
        # Rollback stop fails and leaves the new-release stub broker alive!
        print("rollback stop failed: unit still running", file=sys.stderr)
        sys.exit(1)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        # Switch fails at switch-log OSError after target broker started, then rollback stop fails.
        cmd = self._base_cmd(target, "--hold-limit", "15")
        idx = cmd.index("--switch-log")
        cmd[idx + 1] = str(bad_log_dir)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("rollback stop error", res.stderr)
        # Target broker stayed alive and barrier must NOT be cleared.
        new_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        os.kill(new_pid, 0)
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertTrue(status["active"], msg=status)
        # Guard must be released on exit.
        fd = os.open(self.guard_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_rollback_unchanged_main_pid_rejected_and_keeps_barrier_active(self):
        _write_units(
            self.systemd_dir, self.new_release, self.state_dir, self.comp_path, self.reg_path
        )
        self._start_initial_stub(barrier=True)
        target = _make_release(self.root, "target_rel_samepid", revision="targetsp1", barrier=True)
        bad_log_dir = self.root / "rb_samepid_log_dir"
        bad_log_dir.mkdir()
        first_stop_done = self.root / "first_stop_sp_done.flag"
        first_start_done = self.root / "first_start_sp_done.flag"
        extra = f"""
if cmd == "stop":
    if not Path({str(first_stop_done)!r}).exists():
        Path({str(first_stop_done)!r}).write_text("1", encoding="utf-8")
    else:
        # Rollback stop returns 0 without stopping the target broker.
        sys.exit(0)
if cmd == "start":
    if not Path({str(first_start_done)!r}).exists():
        Path({str(first_start_done)!r}).write_text("1", encoding="utf-8")
    else:
        # Rollback start returns 0 without replacing MainPID.
        sys.exit(0)
"""
        _write_fake_systemctl(
            self.systemctl,
            systemd_dir=self.systemd_dir,
            guard_path=self.guard_path,
            log_path=self.log_path,
            pid_file=self.pid_file,
            stub_broker=self.stub_broker,
            broker_sock=self.broker_sock,
            control_sock=self.control_sock,
            db_path=self.db_path,
            extra_python=extra,
        )
        cmd = self._base_cmd(target, "--hold-limit", "15")
        idx = cmd.index("--switch-log")
        cmd[idx + 1] = str(bad_log_dir)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("was not replaced during rollback", res.stderr)
        status = rpc(self.control_sock, {"op": "maintenance", "args": {"action": "status"}})
        self.assertTrue(status["active"], msg=status)

    def test_incomplete_manifest_and_unverified_or_altered_code_rejected(self):
        self._start_initial_stub(barrier=False)

        # Case A: SHA256SUMS lists only REVISION, omitting executable and Python code.
        rel_only_rev = _make_release(self.root, "rel_only_rev")
        rev_digest = hashlib.sha256((rel_only_rev / "REVISION").read_bytes()).hexdigest()
        (rel_only_rev / "SHA256SUMS").write_text(f"{rev_digest}  ./REVISION\n", encoding="utf-8")
        res_a = subprocess.run(
            self._base_cmd(rel_only_rev), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_a.returncode, 0)

        # Case B: SHA256SUMS omits imported module tools/device-lease/broker.py.
        rel_omit_code = _make_release(self.root, "rel_omit_code")
        kept_lines = [
            line
            for line in (rel_omit_code / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
            if "broker.py" not in line
        ]
        (rel_omit_code / "SHA256SUMS").write_text("\n".join(kept_lines) + "\n", encoding="utf-8")
        res_b = subprocess.run(
            self._base_cmd(rel_omit_code), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_b.returncode, 0)

        # Case C: Imported module device_lease/claims.py altered without updating SHA256SUMS.
        rel_altered_pkg = _make_release(self.root, "rel_altered_pkg")
        (rel_altered_pkg / "device_lease/claims.py").write_text(
            "TAMPERED = True\n", encoding="utf-8"
        )
        res_c = subprocess.run(
            self._base_cmd(rel_altered_pkg), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_c.returncode, 0)

        # Case D: Executable tools/device-lease/device-lease altered.
        rel_altered_cli = _make_release(self.root, "rel_altered_cli")
        (rel_altered_cli / "tools/device-lease/device-lease").write_text(
            "#!/usr/bin/env python3\nprint('tampered')\n", encoding="utf-8"
        )
        res_d = subprocess.run(
            self._base_cmd(rel_altered_cli), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_d.returncode, 0)

        # Case E: Extra unlisted Python file added to release dir.
        rel_extra_file = _make_release(self.root, "rel_extra_file")
        (rel_extra_file / "tools/device-lease/sitecustomize.py").write_text(
            "print('rogue')\n", encoding="utf-8"
        )
        res_e = subprocess.run(
            self._base_cmd(rel_extra_file), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_e.returncode, 0)

        # Case F: Unbacked .pyc inside __pycache__ (no matching verified .py) rejected.
        rel_bad_pyc = _make_release(self.root, "rel_bad_pyc")
        pycache = rel_bad_pyc / "tools/device-lease/__pycache__"
        pycache.mkdir()
        (pycache / "rogue.cpython-312.pyc").write_bytes(b"pyc")
        res_f = subprocess.run(
            self._base_cmd(rel_bad_pyc), capture_output=True, text=True, timeout=10
        )
        self.assertNotEqual(res_f.returncode, 0)

        self.assertFalse(self.log_path.exists())

    def _compile_local_pyc(self, src_path: Path, *, unchecked_hash: bool = False) -> Path:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE"}
        }
        mode = (
            "py_compile.PycInvalidationMode.UNCHECKED_HASH"
            if unchecked_hash
            else "py_compile.PycInvalidationMode.TIMESTAMP"
        )
        proc = subprocess.run(
            [
                "python3",
                "-c",
                "import py_compile, sys; "
                "sys.pycache_prefix = None; "
                f"print(py_compile.compile(sys.argv[1], doraise=True, invalidation_mode={mode}))",
                str(src_path),
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        pyc_path = Path(proc.stdout.strip())
        self.assertEqual(pyc_path.parent, src_path.parent / "__pycache__")
        self.assertTrue(pyc_path.is_file())
        return pyc_path

    def test_valid_manifest_with_backed_pycache_passes(self):
        self._start_initial_stub(barrier=False)
        broker_py = self.new_release / "tools/device-lease/broker.py"
        # Compile with python3 into release-local __pycache__ (ignoring any PYTHONPYCACHEPREFIX).
        self._compile_local_pyc(broker_py)
        res = subprocess.run(
            self._base_cmd(self.new_release), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")

    def test_tampered_valid_pycache_against_verified_source_rejected(self):
        self._start_initial_stub(barrier=False)

        # Case 1: Timestamp + size valid .pyc whose bytecode executes tampered code.
        rel_ts = _make_release(self.root, "rel_tampered_ts_pyc")
        broker_py = rel_ts / "tools/device-lease/broker.py"
        orig_text = broker_py.read_text(encoding="utf-8")
        # Same exact length as orig_text so st_size matches the compiled .pyc header.
        tampered_text = "VERSION = '" + ("X" * len("rel_tampered_ts_pyc")) + "'\n"
        self.assertEqual(len(orig_text), len(tampered_text))
        orig_stat = broker_py.stat()
        broker_py.write_text(tampered_text, encoding="utf-8")
        os.utime(broker_py, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        self._compile_local_pyc(broker_py)
        # Restore the verified source with identical mtime & size; SHA256SUMS passes on broker.py,
        # and Python's import loader would trust the tampered .pyc!
        broker_py.write_text(orig_text, encoding="utf-8")
        os.utime(broker_py, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

        res_ts = subprocess.run(self._base_cmd(rel_ts), capture_output=True, text=True, timeout=15)
        self.assertNotEqual(res_ts.returncode, 0)
        self.assertIn("bytecode mismatch", res_ts.stderr)

        # Case 2: Unchecked-hash valid .pyc whose bytecode executes tampered code.
        rel_hash = _make_release(self.root, "rel_tampered_hash_pyc")
        broker_py_h = rel_hash / "tools/device-lease/broker.py"
        orig_text_h = broker_py_h.read_text(encoding="utf-8")
        tampered_text_h = "VERSION = 'tampered_hash'\n"
        broker_py_h.write_text(tampered_text_h, encoding="utf-8")
        self._compile_local_pyc(broker_py_h, unchecked_hash=True)
        broker_py_h.write_text(orig_text_h, encoding="utf-8")

        res_hash = subprocess.run(
            self._base_cmd(rel_hash), capture_output=True, text=True, timeout=15
        )
        self.assertNotEqual(res_hash.returncode, 0)
        self.assertIn("bytecode mismatch", res_hash.stderr)
        self.assertFalse(self.log_path.exists())


if __name__ == "__main__":
    unittest.main()
