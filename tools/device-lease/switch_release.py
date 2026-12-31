"""Gate-protected release switcher for tools/device-lease (CHE-12526). Standard library only."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import importlib.util
import json
import marshal
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
import time
import types
import uuid

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from device_lease.transport import rpc

DEFAULT_STATE = Path.home() / ".local/state/artemis-device-lease"
DEFAULT_COMPOSITION = Path("/mnt/ssd2/artemis-device-lease/composition.json")
DEFAULT_SYSTEMD_DIR = Path.home() / ".config/systemd/user"

BROKER_UNIT = "artemis-device-lease.service"
REFRESH_SERVICE = "artemis-device-lease-refresh.service"
REFRESH_TIMER = "artemis-device-lease-refresh.timer"
DROPIN_NAME = "50-release.conf"

IN_FLIGHT_STATES = ("active", "fencing", "cleaning", "verifying")
ICT = timezone(timedelta(hours=7))

_SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_EXEC_RE = re.compile(r"^(.+?)/tools/device-lease/device-lease(?:\s+(.*))?$")


class SwitchError(RuntimeError):
    """Expected operational failure during switch-release."""


class HoldLimitExceeded(SwitchError):
    """Guard hold limit reached; automatic rollback required."""


def _ict_now(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, ICT)
    return dt.strftime("%Y-%m-%d %H:%M:%S ICT")


def _read_revision(release_dir: Path) -> str:
    rev = release_dir / "REVISION"
    if rev.is_file():
        text = rev.read_text(encoding="utf-8").strip()
        if text:
            return text
    return release_dir.name


def _verify_pycache_file(pyc_path: Path, src_path: Path, resolved_root: Path) -> None:
    """Validate an unmanifested __pycache__ .pyc file against its verified .py source."""
    stem = pyc_path.name.split(".", 1)[0]
    expected_name = f"{stem}.{sys.implementation.cache_tag}.pyc"
    rel_pyc = pyc_path.relative_to(resolved_root).as_posix()
    if pyc_path.name != expected_name:
        raise SwitchError(f"unverified bytecode with unexpected tag in __pycache__: {rel_pyc}")
    try:
        pyc_bytes = pyc_path.read_bytes()
    except OSError as exc:
        raise SwitchError(f"unreadable bytecode in __pycache__: {rel_pyc}: {exc}") from exc
    if len(pyc_bytes) <= 16 or pyc_bytes[:4] != importlib.util.MAGIC_NUMBER:
        raise SwitchError(f"invalid or magic-mismatched bytecode in __pycache__: {rel_pyc}")
    bit_field = int.from_bytes(pyc_bytes[4:8], "little")
    if bit_field not in (0, 1, 3):
        raise SwitchError(f"unsupported bytecode header flags in __pycache__: {rel_pyc}")
    try:
        src_bytes = src_path.read_bytes()
        expected_code = compile(src_bytes, str(src_path), "exec", dont_inherit=True)
    except (OSError, SyntaxError, ValueError) as exc:
        raise SwitchError(f"failed to compile verified source for {rel_pyc}: {exc}") from exc
    if pyc_bytes[16:] == marshal.dumps(expected_code):
        return
    try:
        loaded = marshal.loads(pyc_bytes[16:])
    except (ValueError, TypeError, EOFError, MemoryError) as exc:
        raise SwitchError(f"corrupt bytecode in __pycache__: {rel_pyc}: {exc}") from exc
    if not isinstance(loaded, types.CodeType) or loaded != expected_code:
        raise SwitchError(f"bytecode mismatch in __pycache__ vs verified source: {rel_pyc}")


def verify_sha256sums(release_dir: Path, sums_path: Path | None = None) -> dict[str, object]:
    """Verify release_dir against a complete SHA256SUMS manifest; fail closed on any gap."""
    if not release_dir.is_dir():
        raise SwitchError(f"target release directory does not exist: {release_dir}")
    if release_dir.is_symlink():
        raise SwitchError(f"target release directory cannot be a symlink: {release_dir}")
    resolved_root = release_dir.resolve()
    cli_rel = "tools/device-lease/device-lease"
    cli_path = resolved_root / cli_rel
    if not cli_path.is_file() or cli_path.is_symlink():
        raise SwitchError(f"target release missing {cli_rel}: {release_dir}")
    if not os.access(cli_path, os.X_OK):
        raise SwitchError(f"target release {cli_rel} is not executable: {release_dir}")

    sums_file = Path(sums_path) if sums_path is not None else release_dir / "SHA256SUMS"
    if not sums_file.is_file() or sums_file.is_symlink():
        raise SwitchError(f"missing SHA256SUMS: {sums_file}")

    resolved_sums = sums_file.resolve()
    try:
        sums_bytes = sums_file.read_bytes()
        sums_text = sums_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SwitchError(f"unreadable SHA256SUMS {sums_file}: {exc}") from exc
    sums_digest = hashlib.sha256(sums_bytes).hexdigest()

    entries: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for raw_line in sums_text.splitlines():
        if not raw_line.strip():
            continue
        match = _SHA_LINE_RE.match(raw_line)
        if match is None:
            raise SwitchError(f"malformed SHA256SUMS line: {raw_line!r}")
        expected_hex, rel_str = match.group(1).lower(), match.group(2)
        if "\x00" in rel_str or "\\" in rel_str or rel_str.startswith("/"):
            raise SwitchError(f"invalid SHA256SUMS path: {rel_str!r}")
        posix = PurePosixPath(rel_str)
        canonical_rel = posix.as_posix()
        if ".." in posix.parts or canonical_rel in ("", "."):
            raise SwitchError(f"path traversal in SHA256SUMS: {rel_str!r}")
        if canonical_rel in seen_paths:
            raise SwitchError(f"duplicate SHA256SUMS entry: {canonical_rel}")
        seen_paths.add(canonical_rel)
        entries.append((expected_hex, canonical_rel))
    if not entries:
        raise SwitchError(f"empty SHA256SUMS: {sums_file}")
    if cli_rel not in seen_paths:
        raise SwitchError(f"SHA256SUMS omits required executable {cli_rel}")

    for expected_hex, rel_str in entries:
        cur = resolved_root
        for part in PurePosixPath(rel_str).parts:
            cur = cur / part
            if cur.is_symlink():
                raise SwitchError(f"symlink not allowed in release dir: {rel_str}")
        candidate = (resolved_root / rel_str).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise SwitchError(f"SHA256SUMS path escapes release dir: {rel_str!r}") from exc
        if not candidate.is_file():
            raise SwitchError(f"missing file listed in SHA256SUMS: {rel_str}")
        h = hashlib.sha256()
        try:
            with candidate.open("rb") as fh:
                while chunk := fh.read(65536):
                    h.update(chunk)
        except OSError as exc:
            raise SwitchError(f"unreadable release file {rel_str}: {exc}") from exc
        if h.hexdigest() != expected_hex:
            raise SwitchError(f"SHA256SUMS mismatch for {rel_str}")

    # Enforce completeness: every non-manifest file in release_dir must be in SHA256SUMS.
    # Inside __pycache__, allow only .pyc files backed by a verified .py in the parent directory.
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current_dir = Path(dirpath)
        for dname in list(dirnames):
            dpath = current_dir / dname
            if dpath.is_symlink():
                raise SwitchError(
                    f"symlink not allowed in release dir: {dpath.relative_to(resolved_root)}"
                )
        if "__pycache__" in dirnames:
            dirnames.remove("__pycache__")
            cache_dir = current_dir / "__pycache__"
            for entry in cache_dir.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    raise SwitchError(
                        f"invalid entry in __pycache__: {entry.relative_to(resolved_root)}"
                    )
                rel_entry = entry.relative_to(resolved_root).as_posix()
                if rel_entry in seen_paths:
                    continue
                if entry.suffix != ".pyc":
                    raise SwitchError(f"non-pyc file in __pycache__: {rel_entry}")
                stem = entry.name.split(".", 1)[0]
                src_path = current_dir / f"{stem}.py"
                src_rel = src_path.relative_to(resolved_root).as_posix()
                if src_rel not in seen_paths:
                    raise SwitchError(f"unbacked bytecode in __pycache__: {rel_entry}")
                _verify_pycache_file(entry, src_path, resolved_root)
        for fname in filenames:
            fpath = current_dir / fname
            if fpath.is_symlink():
                raise SwitchError(
                    f"symlink not allowed in release dir: {fpath.relative_to(resolved_root)}"
                )
            if fpath.resolve() == resolved_sums:
                continue
            rel = fpath.relative_to(resolved_root).as_posix()
            if rel not in seen_paths:
                raise SwitchError(
                    f"unverified file in release dir (missing from SHA256SUMS): {rel}"
                )

    return {
        "sha": _read_revision(resolved_root),
        "sha256sums_digest": sums_digest,
        "file_count": len(entries),
    }


def _parse_exec_start(unit_path: Path, dropin_dir: Path) -> tuple[str, str]:
    if not unit_path.is_file():
        raise SwitchError(f"missing systemd unit: {unit_path}")
    base_exec = None
    for line in unit_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("ExecStart="):
            val = line.split("=", 1)[1].strip()
            base_exec = val or None
    if base_exec is None:
        raise SwitchError(f"unit missing ExecStart=: {unit_path}")

    effective = base_exec
    if dropin_dir.is_dir():
        for conf in sorted(dropin_dir.glob("*.conf")):
            for line in conf.read_text(encoding="utf-8").splitlines():
                if line.startswith("ExecStart="):
                    val = line.split("=", 1)[1].strip()
                    if conf.name > DROPIN_NAME and val:
                        raise SwitchError(f"drop-in {conf} overrides {DROPIN_NAME}")
                    effective = val or None
    if effective is None:
        raise SwitchError(f"effective ExecStart= is empty for {unit_path}")

    match = _EXEC_RE.match(effective)
    if match is None:
        raise SwitchError(f"unexpected ExecStart= format in {unit_path}: {effective}")
    return match.group(1), match.group(2) or ""


class SystemdUnits:
    """Manages drop-ins and systemctl transitions for broker and refresh units."""

    def __init__(self, systemd_dir: Path, systemctl_bin: str):
        self.systemd_dir = Path(systemd_dir)
        self.systemctl_bin = systemctl_bin
        self.specs: dict[str, dict[str, object]] = {}
        self.previous_release: Path | None = None

    def validate_and_snapshot(self) -> Path:
        releases: set[Path] = set()
        specs: dict[str, dict[str, object]] = {}
        for unit in (BROKER_UNIT, REFRESH_SERVICE):
            unit_path = self.systemd_dir / unit
            dropin_dir = self.systemd_dir / f"{unit}.d"
            rel_str, args = _parse_exec_start(unit_path, dropin_dir)
            rel_path = Path(rel_str).resolve()
            releases.add(rel_path)
            dropin_path = dropin_dir / DROPIN_NAME
            prior = dropin_path.read_text(encoding="utf-8") if dropin_path.is_file() else None
            specs[unit] = {
                "args": args,
                "dropin_path": dropin_path,
                "prior_content": prior,
            }
        if len(releases) != 1:
            raise SwitchError(f"units point to different releases: {sorted(map(str, releases))}")
        self.specs = specs
        self.previous_release = next(iter(releases))
        return self.previous_release

    def point_to(self, release_dir: Path) -> None:
        resolved = release_dir.resolve()
        for spec in self.specs.values():
            dropin_path: Path = spec["dropin_path"]  # type: ignore[assignment]
            args: str = spec["args"]  # type: ignore[assignment]
            dropin_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            cmd = f"{resolved}/tools/device-lease/device-lease"
            if args:
                cmd = f"{cmd} {args}"
            content = f"[Service]\nExecStart=\nExecStart={cmd}\n"
            tmp = dropin_path.with_name(f".{dropin_path.name}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(content)
                os.replace(tmp, dropin_path)
            finally:
                tmp.unlink(missing_ok=True)

    def restore(self) -> None:
        for spec in self.specs.values():
            dropin_path: Path = spec["dropin_path"]  # type: ignore[assignment]
            prior: str | None = spec["prior_content"]  # type: ignore[assignment]
            if prior is None:
                dropin_path.unlink(missing_ok=True)
            else:
                dropin_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = dropin_path.with_name(f".{dropin_path.name}.{os.getpid()}.tmp")
                fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(prior)
                    os.replace(tmp, dropin_path)
                finally:
                    tmp.unlink(missing_ok=True)

    def _run(self, *args: str, timeout: float = 30.0) -> str:
        try:
            proc = subprocess.run(
                [self.systemctl_bin, "--user", *args],
                capture_output=True,
                text=True,
                timeout=max(0.05, timeout),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise SwitchError(f"systemctl --user {' '.join(args)} failed: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise SwitchError(f"systemctl --user {' '.join(args)} failed: {detail}")
        return proc.stdout

    def stop_units(self, *, timeout: float = 30.0) -> None:
        self._run("stop", BROKER_UNIT, REFRESH_TIMER, timeout=timeout)

    def daemon_reload(self, *, timeout: float = 30.0) -> None:
        self._run("daemon-reload", timeout=timeout)

    def start_units(self, *, timeout: float = 30.0) -> None:
        self._run("start", BROKER_UNIT, REFRESH_TIMER, timeout=timeout)

    def try_read_main_pid(self, *, timeout: float = 10.0) -> int | None:
        try:
            out = self._run("show", BROKER_UNIT, "--property=ActiveState,MainPID", timeout=timeout)
        except SwitchError:
            return None
        props: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        try:
            pid = int(props.get("MainPID", "0"))
        except ValueError:
            return None
        if pid <= 0:
            return None
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        return pid

    def verify_running_release(
        self, expected_release: Path, *, pid: int, forbidden_pid: int | None = None
    ) -> None:
        expected_resolved = expected_release.resolve()
        for unit in (BROKER_UNIT, REFRESH_SERVICE):
            rel_str, _ = _parse_exec_start(self.systemd_dir / unit, self.systemd_dir / f"{unit}.d")
            if Path(rel_str).resolve() != expected_resolved:
                raise SwitchError(
                    f"{unit} effective release {rel_str} does not match expected {expected_resolved}"
                )
        if forbidden_pid is not None and forbidden_pid > 0 and pid == forbidden_pid:
            raise SwitchError(f"{BROKER_UNIT} MainPID {pid} was not replaced during rollback")
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        if cmdline_path.is_file():
            try:
                raw_args = cmdline_path.read_bytes().split(b"\x00")
            except OSError as exc:
                raise SwitchError(f"{BROKER_UNIT} MainPID {pid} cmdline unreadable: {exc}") from exc
            for raw_arg in raw_args:
                if not raw_arg:
                    continue
                arg = raw_arg.decode("utf-8", errors="replace")
                match = _EXEC_RE.match(arg)
                if match is not None and Path(match.group(1)).resolve() != expected_resolved:
                    raise SwitchError(
                        f"{BROKER_UNIT} MainPID {pid} running {arg}, expected {expected_resolved}"
                    )

    def check_broker_active(self, *, timeout: float = 10.0) -> int:
        out = self._run("show", BROKER_UNIT, "--property=ActiveState,MainPID", timeout=timeout)
        props: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        if props.get("ActiveState") != "active":
            raise SwitchError(f"{BROKER_UNIT} ActiveState={props.get('ActiveState')!r}")
        try:
            pid = int(props.get("MainPID", "0"))
        except ValueError as exc:
            raise SwitchError(f"invalid MainPID: {props.get('MainPID')!r}") from exc
        if pid <= 0:
            raise SwitchError(f"{BROKER_UNIT} MainPID={pid}")
        try:
            os.kill(pid, 0)
        except OSError as exc:
            raise SwitchError(f"{BROKER_UNIT} MainPID {pid} is not alive") from exc
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.is_file():
            try:
                text = stat_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise SwitchError(f"{BROKER_UNIT} MainPID {pid} stat unreadable: {exc}") from exc
            rparen = text.rfind(")")
            if rparen != -1:
                fields = text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    raise SwitchError(f"{BROKER_UNIT} MainPID {pid} is zombie")
        return pid


def _read_group_states(db_path: Path) -> tuple[list[tuple[str, str]], dict[str, int]]:
    if not db_path.is_file():
        raise SwitchError(f"broker database missing: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            in_flight = [
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT lease_id, state FROM broker_groups "
                    "WHERE state IN ('active', 'fencing', 'cleaning', 'verifying') "
                    "ORDER BY lease_id"
                ).fetchall()
            ]
            counts = {
                state: count
                for state, count in conn.execute(
                    "SELECT state, COUNT(*) FROM broker_groups GROUP BY state"
                ).fetchall()
            }
    except sqlite3.Error as exc:
        raise SwitchError(f"SQLite read-only check failed: {exc}") from exc
    return in_flight, counts


def _acquire_guard(guard_path: Path, timeout: float) -> int:
    fd = os.open(guard_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SwitchError(f"guard lock timeout after {timeout}s") from None
                time.sleep(min(0.05, remaining))
    except BaseException:
        os.close(fd)
        raise


def _release_guard(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _acquire_guard_drained(
    guard_path: Path,
    db_path: Path,
    *,
    guard_timeout: float,
    drain_timeout: float,
    drain_retry_interval: float,
) -> tuple[int, float, dict[str, int]]:
    drain_deadline = time.monotonic() + max(0.0, drain_timeout)
    while True:
        fd = _acquire_guard(guard_path, guard_timeout)
        hold_started = time.monotonic()
        try:
            in_flight, group_counts = _read_group_states(db_path)
            if not in_flight:
                return fd, hold_started, group_counts
        except BaseException:
            _release_guard(fd)
            raise
        _release_guard(fd)
        remaining = drain_deadline - time.monotonic()
        if remaining <= 0:
            raise SwitchError(f"drain timeout ({drain_timeout}s): in-flight groups {in_flight}")
        time.sleep(min(drain_retry_interval, remaining))


def _sleep_until_or_hold_limit(duration: float, hold_deadline: float) -> None:
    end = time.monotonic() + max(0.0, duration)
    while True:
        now = time.monotonic()
        if now >= hold_deadline:
            raise HoldLimitExceeded("guard hold limit exceeded")
        if now >= end:
            return
        time.sleep(min(0.05, end - now, hold_deadline - now))


def _check_hold_limit(hold_deadline: float) -> float:
    remaining = hold_deadline - time.monotonic()
    if remaining <= 0:
        raise HoldLimitExceeded("guard hold limit exceeded")
    return remaining


def _probe_maintenance(control_socket: Path, *, emergency_rollback: bool) -> bool:
    """Return True if running broker supports maintenance barrier, False if old broker/emergency."""
    try:
        res = rpc(control_socket, {"op": "maintenance", "args": {"action": "status"}}, timeout=5)
    except (OSError, ValueError, TimeoutError) as exc:
        if emergency_rollback:
            return False
        raise SwitchError(f"control socket unavailable: {exc}") from exc
    if "code" in res:
        if res["code"] == "invalid_request":
            return False
        if emergency_rollback:
            return False
        raise SwitchError(f"maintenance status refused: {res['code']}")
    if "active" not in res:
        raise SwitchError("invalid maintenance status response")
    return True


def _maintenance_begin(control_socket: Path, *, owner: str, reason: str, timeout: float) -> None:
    rpc_timeout = max(15.0, timeout + 5.0)
    try:
        res = rpc(
            control_socket,
            {
                "op": "maintenance",
                "args": {
                    "action": "begin",
                    "timeout": timeout,
                    "reason": reason,
                    "owner": owner,
                },
            },
            timeout=rpc_timeout,
        )
    except (OSError, ValueError, TimeoutError) as exc:
        raise SwitchError(f"maintenance begin failed: {exc}") from exc
    if "code" in res:
        raise SwitchError(f"maintenance begin refused: {res['code']}")


def _maintenance_end_and_verify(control_socket: Path, *, owner: str) -> None:
    try:
        res = rpc(
            control_socket,
            {"op": "maintenance", "args": {"action": "end", "owner": owner}},
            timeout=15,
        )
        if "code" in res:
            raise SwitchError(f"maintenance end refused: {res['code']}")
        readback = rpc(
            control_socket, {"op": "maintenance", "args": {"action": "status"}}, timeout=15
        )
    except (OSError, ValueError, TimeoutError) as exc:
        raise SwitchError(f"maintenance end failed: {exc}") from exc
    if "code" in readback or readback.get("active") is not False:
        raise SwitchError(f"maintenance end readback still active: {readback}")


def _wait_startup_checks(socket_path: Path, control_socket: Path, *, timeout: float) -> bool:
    """Wait for broker.sock inventory and control.sock status; return True if target has barrier."""
    deadline = time.monotonic() + max(0.5, timeout)
    last_err: str = "timeout"
    while time.monotonic() < deadline:
        try:
            inv = rpc(socket_path, {"op": "inventory", "args": {}}, timeout=5)
            if "code" in inv:
                last_err = f"inventory refused: {inv['code']}"
            else:
                ctrl = rpc(
                    control_socket,
                    {"op": "maintenance", "args": {"action": "status"}},
                    timeout=5,
                )
                if "active" in ctrl:
                    return True
                if ctrl.get("code") == "invalid_request":
                    return False
                last_err = f"control status unexpected: {ctrl}"
        except (OSError, ValueError, TimeoutError) as exc:
            last_err = str(exc)
        time.sleep(0.05)
    raise SwitchError(f"startup checks failed within {timeout}s: {last_err}")


def _append_switch_log(log_path: Path, entry: dict[str, object]) -> None:
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    record = {"time_ict": _ict_now(now), "time_utc": now, **entry}
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _resolve_paths(args: argparse.Namespace) -> dict[str, Path]:
    state_dir = Path(args.state_dir)
    guard_path = Path(args.guard_path) if args.guard_path else None
    control_socket = Path(args.control_socket) if args.control_socket else None
    if guard_path is None or control_socket is None:
        comp_path = Path(args.composition)
        if not comp_path.is_file():
            raise SwitchError(f"composition file not found: {comp_path}")
        comp = json.loads(comp_path.read_text(encoding="utf-8"))
        if guard_path is None:
            if not isinstance(comp.get("guard_path"), str) or not comp["guard_path"]:
                raise SwitchError("composition missing guard_path")
            guard_path = Path(comp["guard_path"])
        if control_socket is None:
            if (
                not isinstance(comp.get("leader_control_socket"), str)
                or not comp["leader_control_socket"]
            ):
                raise SwitchError("composition missing leader_control_socket")
            control_socket = Path(comp["leader_control_socket"])
    return {
        "state_dir": state_dir,
        "guard_path": guard_path,
        "control_socket": control_socket,
        "socket_path": Path(args.socket) if args.socket else state_dir / "broker.sock",
        "db_path": Path(args.db_path) if args.db_path else state_dir / "leases.sqlite3",
        "systemd_dir": Path(args.systemd_dir),
        "switch_log": Path(args.switch_log)
        if args.switch_log
        else state_dir / "switch-release.log",
    }


def run_switch(args: argparse.Namespace) -> int:
    target_raw = args.target or args.target_flag
    if not target_raw:
        raise SwitchError("target release directory is required")
    target_dir = Path(target_raw).resolve()
    paths = _resolve_paths(args)

    # Step 1: Verify target release against its SHA256SUMS.
    target_meta = verify_sha256sums(target_dir, Path(args.sha256sums) if args.sha256sums else None)

    units = SystemdUnits(paths["systemd_dir"], args.systemctl_bin)
    barrier_owner: str | None = None
    guard_fd: int | None = None
    hold_started: float | None = None
    unit_transition_started = False

    try:
        # Step 2: If running broker has maintenance barrier, enter maintenance begin.
        if not args.skip_maintenance:
            has_barrier = _probe_maintenance(
                paths["control_socket"], emergency_rollback=args.emergency_rollback
            )
            if has_barrier:
                owner = (
                    args.maintenance_owner or f"switch-release-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                )
                _maintenance_begin(
                    paths["control_socket"],
                    owner=owner,
                    reason=args.reason,
                    timeout=args.drain_timeout,
                )
                barrier_owner = owner

        # Step 3 & 4: Take guard (60s timeout) and verify read-only SQLite drain (20m limit).
        guard_fd, hold_started, _ = _acquire_guard_drained(
            paths["guard_path"],
            paths["db_path"],
            guard_timeout=args.guard_timeout,
            drain_timeout=args.drain_timeout,
            drain_retry_interval=args.drain_retry_interval,
        )
        hold_deadline = hold_started + args.hold_limit

        # Pre-switch unit and drill-return validation (while barrier cleanup still runs on error).
        previous_release = units.validate_and_snapshot()
        return_meta: dict[str, object] | None = None
        if args.drill:
            if previous_release == target_dir:
                raise SwitchError("--drill target must differ from current running release")
            return_sums = Path(args.return_sha256sums) if args.return_sha256sums else None
            return_meta = verify_sha256sums(previous_release, return_sums)

        # Step 5 & 6 helper: switch units, settle, verify active + alive + SQLite + log.
        def _apply_and_verify(
            dest_dir: Path,
            from_dir: Path,
            meta: dict[str, object],
            action: str,
        ) -> None:
            nonlocal unit_transition_started
            assert hold_started is not None
            _check_hold_limit(hold_deadline)
            unit_transition_started = True
            units.stop_units(timeout=min(args.systemctl_timeout, _check_hold_limit(hold_deadline)))
            units.point_to(dest_dir)
            units.daemon_reload(
                timeout=min(args.systemctl_timeout, _check_hold_limit(hold_deadline))
            )
            units.start_units(timeout=min(args.systemctl_timeout, _check_hold_limit(hold_deadline)))
            _sleep_until_or_hold_limit(args.settle_seconds, hold_deadline)
            pid = units.check_broker_active(
                timeout=min(args.systemctl_timeout, _check_hold_limit(hold_deadline))
            )
            post_in_flight, post_counts = _read_group_states(paths["db_path"])
            if post_in_flight:
                raise SwitchError(f"in-flight groups appeared during guard hold: {post_in_flight}")
            _append_switch_log(
                paths["switch_log"],
                {
                    "action": action,
                    "from_release": str(from_dir),
                    "to_release": str(dest_dir),
                    "sha": meta["sha"],
                    "sha256sums_digest": meta.get("sha256sums_digest"),
                    "main_pid": pid,
                    "group_states": post_counts,
                    "guard_held_seconds": round(time.monotonic() - hold_started, 3),
                    "outcome": "ok",
                },
            )

        if args.drill:
            assert return_meta is not None
            _apply_and_verify(target_dir, previous_release, target_meta, "drill_back")
            _apply_and_verify(previous_release, target_dir, return_meta, "drill_forward")
        else:
            _apply_and_verify(target_dir, previous_release, target_meta, "switch")

        # Step 7: Release guard, run startup checks, then end maintenance barrier if owned.
        _release_guard(guard_fd)
        guard_fd = None

        target_has_barrier = _wait_startup_checks(
            paths["socket_path"], paths["control_socket"], timeout=args.startup_timeout
        )
        if barrier_owner is not None and target_has_barrier:
            _maintenance_end_and_verify(paths["control_socket"], owner=barrier_owner)
            barrier_owner = None
        return 0

    except Exception as exc:
        if unit_transition_started and units.previous_release is not None:
            rollback_ok = True
            if guard_fd is None:
                # Guard was already released in Step 7 before startup/maintenance-end failed.
                # Reacquire guard with a fresh drain check before any rollback unit change.
                try:
                    guard_fd, hold_started, _ = _acquire_guard_drained(
                        paths["guard_path"],
                        paths["db_path"],
                        guard_timeout=args.guard_timeout,
                        drain_timeout=args.drain_timeout,
                        drain_retry_interval=args.drain_retry_interval,
                    )
                except Exception as guard_exc:
                    rollback_ok = False
                    print(
                        f"switch-release: rollback aborted (guard/drain failed): {guard_exc}",
                        file=sys.stderr,
                    )
            if rollback_ok:
                try:
                    pre_rollback_pid = units.try_read_main_pid(timeout=args.systemctl_timeout)
                    try:
                        units.stop_units(timeout=args.systemctl_timeout)
                    except SwitchError as stop_exc:
                        rollback_ok = False
                        print(f"switch-release: rollback stop error: {stop_exc}", file=sys.stderr)
                    try:
                        units.restore()
                        units.daemon_reload(timeout=args.systemctl_timeout)
                    except (SwitchError, OSError) as restore_exc:
                        rollback_ok = False
                        print(
                            f"switch-release: rollback restore error: {restore_exc}",
                            file=sys.stderr,
                        )
                    if rollback_ok:
                        try:
                            units.start_units(timeout=args.systemctl_timeout)
                            rb_pid = units.check_broker_active(timeout=args.systemctl_timeout)
                            units.verify_running_release(
                                units.previous_release,
                                pid=rb_pid,
                                forbidden_pid=pre_rollback_pid,
                            )
                        except SwitchError as start_exc:
                            rollback_ok = False
                            print(
                                f"switch-release: rollback start/verify error: {start_exc}",
                                file=sys.stderr,
                            )
                finally:
                    _release_guard(guard_fd)
                    guard_fd = None
                try:
                    _append_switch_log(
                        paths["switch_log"],
                        {
                            "action": "rollback",
                            "from_release": str(target_dir),
                            "to_release": str(units.previous_release),
                            "sha": _read_revision(units.previous_release),
                            "guard_held_seconds": (
                                round(time.monotonic() - hold_started, 3)
                                if hold_started is not None
                                else 0.0
                            ),
                            "outcome": str(exc) if rollback_ok else f"rollback_failed: {exc}",
                        },
                    )
                except OSError:
                    pass
            if rollback_ok and barrier_owner is not None:
                try:
                    if _wait_startup_checks(
                        paths["socket_path"], paths["control_socket"], timeout=args.startup_timeout
                    ):
                        _maintenance_end_and_verify(paths["control_socket"], owner=barrier_owner)
                        barrier_owner = None
                except (SwitchError, OSError, ValueError, TimeoutError) as end_exc:
                    print(
                        f"switch-release: rollback maintenance end warning: {end_exc}",
                        file=sys.stderr,
                    )
        else:
            _release_guard(guard_fd)
            guard_fd = None
            if barrier_owner is not None:
                try:
                    _maintenance_end_and_verify(paths["control_socket"], owner=barrier_owner)
                    barrier_owner = None
                except (SwitchError, OSError, ValueError, TimeoutError) as end_exc:
                    print(
                        f"switch-release: maintenance end warning: {end_exc}",
                        file=sys.stderr,
                    )
        print(f"switch-release: {exc}", file=sys.stderr)
        return 1
    finally:
        _release_guard(guard_fd)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gate-protected unit switch and rollback drill for artemis device-lease."
    )
    parser.add_argument("target", nargs="?", help="Target release directory")
    parser.add_argument("--target", dest="target_flag", help="Target release directory")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE))
    parser.add_argument("--composition", default=str(DEFAULT_COMPOSITION))
    parser.add_argument("--guard-path")
    parser.add_argument("--control-socket")
    parser.add_argument("--socket")
    parser.add_argument("--db-path")
    parser.add_argument("--systemd-dir", default=str(DEFAULT_SYSTEMD_DIR))
    parser.add_argument("--switch-log")
    parser.add_argument("--sha256sums")
    parser.add_argument("--return-sha256sums")
    parser.add_argument("--drill", action="store_true")
    parser.add_argument("--emergency-rollback", action="store_true")
    parser.add_argument("--skip-maintenance", action="store_true")
    parser.add_argument("--maintenance-owner")
    parser.add_argument("--reason", default="switch-release")
    parser.add_argument("--guard-timeout", type=float, default=60.0)
    parser.add_argument("--drain-timeout", type=float, default=1200.0)
    parser.add_argument("--drain-retry-interval", type=float, default=30.0)
    parser.add_argument("--hold-limit", type=float, default=300.0)
    parser.add_argument("--settle-seconds", type=float, default=10.0)
    parser.add_argument("--startup-timeout", type=float, default=30.0)
    parser.add_argument("--systemctl-timeout", type=float, default=30.0)
    parser.add_argument("--systemctl-bin", default="systemctl")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_switch(args)


if __name__ == "__main__":
    raise SystemExit(main())
