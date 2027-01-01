"""1-min shared-adb watchdog that restarts only inside the broker maintenance barrier."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from device_lease.transport import rpc
from refresh import usb_adb_serials
from registry import DeviceRegistry

DEFAULT_ADB_UNIT = "artemis-shared-adb.service"
DEFAULT_SYSFS_ROOT = Path("/sys/bus/usb/devices")
SYSTEMCTL_TIMEOUT = 5.0


def _monitored_rig_serials(registry_path):
    registry = DeviceRegistry.load(registry_path)
    return {
        d.device_id
        for d in registry.devices()
        if d.pool == "rig" and d.kind == "physical" and not d.restricted and d.identity_confirmed
    }


def _read_adb_devices(adb_bin):
    try:
        proc = subprocess.run(
            [adb_bin, "devices"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"adb-watchdog: adb devices failed: {exc}", file=sys.stderr)
        return False, {}, set()
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        print(f"adb-watchdog: adb devices exited {proc.returncode}: {detail}", file=sys.stderr)
        return False, {}, set()
    parsed = {}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("*") or line == "List of devices attached":
            continue
        parts = line.split()
        if len(parts) >= 2:
            parsed[parts[0]] = parts[1]
    ready = {serial for serial, status in parsed.items() if status == "device"}
    return True, parsed, ready


def _clean_serials(raw):
    if not isinstance(raw, list):
        return []
    return sorted({s for s in raw if isinstance(s, str) and s.strip()})


def _clean_barrier(raw):
    if not isinstance(raw, dict):
        return None
    owner = raw.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        return None
    expected_ready = [s for s in raw.get("expected_ready", []) if isinstance(s, str) and s.strip()]
    expected_present = [
        s for s in raw.get("expected_present", []) if isinstance(s, str) and s.strip()
    ]
    pending_owner = raw.get("pending_owner")
    adb_unit = raw.get("adb_unit")
    reason = raw.get("reason")
    return {
        "owner": owner,
        # False: intent persisted before `maintenance begin`; the broker may or may not hold it.
        "confirmed": raw.get("confirmed", True) is not False,
        "pending_owner": (
            pending_owner if isinstance(pending_owner, str) and pending_owner.strip() else None
        ),
        "adb_unit": adb_unit
        if isinstance(adb_unit, str) and adb_unit.strip()
        else DEFAULT_ADB_UNIT,
        "expected_ready": sorted(set(expected_ready)),
        "expected_present": sorted(set(expected_present)),
        "overdue": _clean_serials(raw.get("overdue")),
        "reason": reason if isinstance(reason, str) and reason.strip() else "adb-watchdog:recover",
    }


def _new_owner():
    return f"adb-watchdog-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def _clean_audit(raw):
    if not isinstance(raw, dict):
        return None
    text_keys = ("restart_id", "owner", "unit", "outcome", "reason")
    if any(not isinstance(raw.get(k), str) or not raw[k].strip() for k in text_keys):
        return None
    if any(raw.get(k) is not None and type(raw.get(k)) is not int for k in ("old_pid", "new_pid")):
        return None
    missing = raw.get("missing_serials")
    if not isinstance(missing, list) or any(not isinstance(m, str) or not m for m in missing):
        return None
    return {
        "restart_id": raw["restart_id"],
        "owner": raw["owner"],
        "unit": raw["unit"],
        "old_pid": raw.get("old_pid"),
        "new_pid": raw.get("new_pid"),
        "missing_serials": list(missing),
        "outcome": raw["outcome"],
        "reason": raw["reason"],
    }


def _load_state(path):
    default = {
        "missing_since": {},
        "restart_suppressed": [],
        "retry_after": None,
        "last_ready_rig": [],
        "barrier": None,
        "pending_audit": None,
    }
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    missing = data.get("missing_since")
    retry_after = data.get("retry_after")
    if not isinstance(missing, dict):
        missing = {}
    clean_missing = {
        k: float(v) for k, v in missing.items() if isinstance(k, str) and type(v) in (int, float)
    }
    clean_retry = float(retry_after) if type(retry_after) in (int, float) else None
    return {
        "missing_since": clean_missing,
        "restart_suppressed": _clean_serials(data.get("restart_suppressed")),
        "retry_after": clean_retry,
        "last_ready_rig": _clean_serials(data.get("last_ready_rig")),
        "barrier": _clean_barrier(data.get("barrier")),
        "pending_audit": _clean_audit(data.get("pending_audit")),
    }


def _save_state(path, state):
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _unit_main_pid(systemctl_bin, adb_unit):
    try:
        out = subprocess.check_output(
            [systemctl_bin, "--user", "show", adb_unit, "--property=MainPID", "--value"],
            text=True,
            timeout=SYSTEMCTL_TIMEOUT,
        ).strip()
        pid = int(out)
        return pid if pid > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _unit_active_state(systemctl_bin, adb_unit):
    """Return the unit's ActiveState, or None when systemd did not answer (unknown)."""
    try:
        out = subprocess.check_output(
            [systemctl_bin, "--user", "show", adb_unit, "--property=ActiveState", "--value"],
            text=True,
            timeout=SYSTEMCTL_TIMEOUT,
        ).strip()
        return out or None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"adb-watchdog: systemctl show {adb_unit} failed: {exc}", file=sys.stderr)
        return None


def _end_barrier(control_socket, owner):
    for attempt in range(3):
        try:
            resp = rpc(
                control_socket,
                {"op": "maintenance", "args": {"action": "end", "owner": owner}},
                timeout=15,
            )
            if "code" not in resp:
                return "ended"
            print(f"adb-watchdog: maintenance end refused: {resp['code']}", file=sys.stderr)
            if resp["code"] == "maintenance_not_yours":
                return "not_yours"
        except (OSError, ValueError, TimeoutError) as exc:
            print(f"adb-watchdog: maintenance end error: {exc}", file=sys.stderr)
        if attempt < 2:
            time.sleep(0.2)
    return "error"


def _record_audit(control_socket, record):
    """Send one restart audit; "acked" includes a duplicate of an already committed record."""
    try:
        resp = rpc(control_socket, {"op": "record-adb-restart", "args": dict(record)}, timeout=15)
    except (OSError, ValueError, TimeoutError) as exc:
        print(f"adb-watchdog: record-adb-restart failed: {exc}", file=sys.stderr)
        return "error"
    if isinstance(resp, dict) and resp.get("recorded") is True:
        return "acked"
    code = resp.get("code") if isinstance(resp, dict) else None
    print(f"adb-watchdog: record-adb-restart refused: {code}", file=sys.stderr)
    if code == "maintenance_not_yours":
        return "not_yours"
    return "error"


def _flush_pending_audit(control_socket, state_path, state):
    """Return None once no restart audit is pending, else the result that ends this run."""
    record = state.get("pending_audit")
    if record is None:
        return None
    status = _record_audit(control_socket, record)
    if status == "acked":
        state["pending_audit"] = None
        _save_state(state_path, state)
        return None
    if status == "not_yours":
        # The broker committed no record for this restart_id and the barrier is no longer this
        # owner's: an operator overrode it. Retrying cannot succeed; keep the record in the journal.
        state["pending_audit"] = None
        state["barrier"] = None
        _save_state(state_path, state)
        print(
            f"adb-watchdog: restart audit unrecordable, barrier lost: {json.dumps(record)}",
            file=sys.stderr,
        )
        return {
            "action": "barrier_failed",
            "code": "maintenance_not_yours",
            "audit_unrecorded": record,
            "unit": record["unit"],
            "exit_code": 1,
        }
    barrier = state.get("barrier")
    print(
        f"adb-watchdog: restart audit {record['restart_id']} pending; keeping barrier",
        file=sys.stderr,
    )
    return {
        "action": "barrier_held",
        "reason": "audit_pending",
        "restart_id": record["restart_id"],
        "owner": barrier["owner"] if barrier else None,
        "barrier_held": barrier is not None,
        "unit": record["unit"],
        "exit_code": 1,
    }


def _reconcile_unconfirmed(control_socket, state_path, state):
    """End a barrier whose begin response never arrived; None once that is settled."""
    owner = state["barrier"]["owner"]
    end_status = _end_barrier(control_socket, owner)
    if end_status in {"ended", "not_yours"}:
        print(
            f"adb-watchdog: reconciled unconfirmed barrier owner={owner} result={end_status}",
            file=sys.stderr,
        )
        state["barrier"] = None
        _save_state(state_path, state)
        return None
    return {
        "action": "barrier_unreconciled",
        "reason": "begin_unreconciled",
        "owner": owner,
        "exit_code": 1,
    }


def _reconcile_rotate(control_socket, state_path, state):
    """Reconcile an interrupted barrier-owner rotation before reading or restarting."""
    barrier = state.get("barrier")
    if barrier is None or not barrier.get("pending_owner"):
        return None
    old_owner = barrier["owner"]
    next_owner = barrier["pending_owner"]
    try:
        next_status = rpc(
            control_socket,
            {"op": "maintenance", "args": {"action": "status", "owner": next_owner}},
            timeout=15,
        )
        if next_status.get("yours"):
            barrier["owner"] = next_owner
            barrier["pending_owner"] = None
            _save_state(state_path, state)
            return None
        if not next_status.get("active"):
            state["barrier"] = None
            state["retry_after"] = None
            _save_state(state_path, state)
            return None
        old_status = rpc(
            control_socket,
            {"op": "maintenance", "args": {"action": "status", "owner": old_owner}},
            timeout=15,
        )
    except (OSError, ValueError, TimeoutError) as exc:
        print(f"adb-watchdog: maintenance rotate reconcile failed: {exc}", file=sys.stderr)
        return {
            "action": "barrier_held",
            "reason": "control_unavailable",
            "owner": old_owner,
            "barrier_held": True,
            "exit_code": 1,
        }
    if old_status.get("yours"):
        barrier["pending_owner"] = None
        _save_state(state_path, state)
        return None
    state["barrier"] = None
    state["retry_after"] = None
    _save_state(state_path, state)
    return {
        "action": "barrier_failed",
        "code": "maintenance_not_yours",
        "unit": barrier["adb_unit"],
        "exit_code": 1,
    }


def _rotate_for_restart(control_socket, state_path, state, adb_unit):
    """Atomically verify ownership and drain, and rotate owner token before a recovery restart."""
    barrier = state["barrier"]
    owner = barrier["owner"]
    next_owner = _new_owner()
    barrier["pending_owner"] = next_owner
    _save_state(state_path, state)
    try:
        rot = rpc(
            control_socket,
            {
                "op": "maintenance",
                "args": {"action": "rotate", "owner": owner, "next_owner": next_owner},
            },
            timeout=15,
        )
    except (OSError, ValueError, TimeoutError) as exc:
        print(f"adb-watchdog: maintenance rotate failed: {exc}", file=sys.stderr)
        return None, {
            "action": "barrier_held",
            "reason": "control_unavailable",
            "owner": owner,
            "barrier_held": True,
            "exit_code": 1,
        }
    if "code" in rot:
        barrier["pending_owner"] = None
        code = rot["code"]
        if code == "maintenance_not_yours":
            state["barrier"] = None
            state["retry_after"] = None
            _save_state(state_path, state)
            return None, {
                "action": "barrier_failed",
                "code": "maintenance_not_yours",
                "unit": adb_unit,
                "exit_code": 1,
            }
        _save_state(state_path, state)
        return None, {
            "action": "barrier_held",
            "reason": "drain_pending" if code == "maintenance_draining" else code,
            "owner": owner,
            "barrier_held": True,
            "exit_code": 1,
        }
    barrier["owner"] = next_owner
    barrier["pending_owner"] = None
    _save_state(state_path, state)
    return next_owner, None


def _check_ready(systemctl_bin, adb_unit, adb_bin, rig_serials, expected_ready, expected_present):
    # Probe only a confirmed-active managed unit: `adb devices` auto-starts an unmanaged server.
    if _unit_active_state(systemctl_bin, adb_unit) != "active":
        return False, set(), set()
    ok_after, parsed_after, ready_all_after = _read_adb_devices(adb_bin)
    ready_after = ready_all_after & rig_serials
    passed = (
        ok_after
        and expected_ready.issubset(ready_after)
        and expected_present.issubset(set(parsed_after))
    )
    return passed, ready_after, set(parsed_after)


def _restart_and_verify(
    *,
    control_socket,
    state_path,
    state,
    owner,
    adb_unit,
    adb_bin,
    systemctl_bin,
    rig_serials,
    expected_ready,
    expected_present,
    overdue,
    reason,
    ready_timeout,
):
    old_pid = _unit_main_pid(systemctl_bin, adb_unit)
    # Persist the audit before acting, so a crash mid-restart still yields a record next run.
    record = {
        "restart_id": uuid.uuid4().hex,
        "owner": owner,
        "unit": adb_unit,
        "old_pid": old_pid,
        "new_pid": None,
        "missing_serials": list(overdue),
        "outcome": "interrupted",
        "reason": reason,
    }
    state["pending_audit"] = record
    _save_state(state_path, state)
    try:
        proc = subprocess.run(
            [systemctl_bin, "--user", "restart", adb_unit],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        restart_ok = proc.returncode == 0
        if not restart_ok:
            print(
                f"adb-watchdog: systemctl restart {adb_unit} exited {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()}",
                file=sys.stderr,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        restart_ok = False
        print(f"adb-watchdog: systemctl restart error: {exc}", file=sys.stderr)

    new_pid = _unit_main_pid(systemctl_bin, adb_unit)
    ready_after = set()
    outcome = "restart_failed"
    if restart_ok:
        deadline = time.monotonic() + float(ready_timeout)
        adb_ready = False
        while True:
            passed, ready_after, present_after = _check_ready(
                systemctl_bin, adb_unit, adb_bin, rig_serials, expected_ready, expected_present
            )
            if passed:
                adb_ready = True
                # Persist with the audit so a lost acknowledgement cannot rearm a stuck phone.
                attempted = set(overdue) | set(state["barrier"]["overdue"])
                suppressed = (set(state["restart_suppressed"]) | attempted) - present_after
                state["restart_suppressed"] = sorted(suppressed)
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        outcome = "restarted" if adb_ready else "restart_unready"

    record.update(new_pid=new_pid, outcome=outcome)
    _save_state(state_path, state)
    audit_block = _flush_pending_audit(control_socket, state_path, state)
    return old_pid, new_pid, outcome, ready_after, audit_block


def _finish_outcome(
    *,
    control_socket,
    state_path,
    state,
    owner,
    adb_unit,
    old_pid,
    new_pid,
    outcome,
    ready_after,
    expected_ready,
    overdue,
    now,
    retry_seconds,
    audit_block,
):
    if audit_block is not None:
        # No barrier is released before its restart audit is acknowledged.
        if outcome != "restarted" and state.get("barrier") is not None:
            state["retry_after"] = now + retry_seconds
            _save_state(state_path, state)
        return dict(audit_block, outcome=outcome, old_pid=old_pid, new_pid=new_pid, overdue=overdue)

    if outcome == "restarted":
        end_status = _end_barrier(control_socket, owner)
        if end_status == "ended":
            state["barrier"] = None
            state["missing_since"] = {}
            state["retry_after"] = None
            state["last_ready_rig"] = sorted(ready_after)
            _save_state(state_path, state)
            print(
                f"adb-watchdog: restarted {adb_unit} old_pid={old_pid} new_pid={new_pid} "
                f"overdue={overdue} expected_ready={sorted(expected_ready)} "
                f"ready_after={sorted(ready_after)}",
                file=sys.stderr,
            )
            return {
                "action": "restarted",
                "unit": adb_unit,
                "old_pid": old_pid,
                "new_pid": new_pid,
                "overdue": overdue,
                "ready_before": sorted(expected_ready),
                "ready_after": sorted(ready_after),
                "exit_code": 0,
            }
        if end_status == "not_yours":
            state["barrier"] = None
            _save_state(state_path, state)
            return {
                "action": "barrier_failed",
                "code": "maintenance_not_yours",
                "unit": adb_unit,
                "exit_code": 1,
            }
        _save_state(state_path, state)
        return {
            "action": "barrier_held",
            "reason": "end_barrier_failed",
            "owner": owner,
            "barrier_held": True,
            "unit": adb_unit,
            "exit_code": 1,
        }

    state["retry_after"] = now + retry_seconds
    _save_state(state_path, state)
    print(
        f"adb-watchdog: keeping barrier owner={owner} outcome={outcome} "
        f"missing_ready={sorted(expected_ready - ready_after)} retry_after={state['retry_after']}",
        file=sys.stderr,
    )
    return {
        "action": "restart_failed",
        "outcome": outcome,
        "barrier_held": True,
        "owner": owner,
        "unit": adb_unit,
        "old_pid": old_pid,
        "new_pid": new_pid,
        "overdue": overdue,
        "missing_ready": sorted(expected_ready - ready_after),
        "exit_code": 1,
    }


def run_watchdog(
    *,
    control_socket,
    registry_path,
    state_dir,
    adb_unit=DEFAULT_ADB_UNIT,
    adb_bin="adb",
    systemctl_bin="systemctl",
    sysfs_root=DEFAULT_SYSFS_ROOT,
    missing_seconds=120.0,
    retry_seconds=600.0,
    begin_timeout=30.0,
    ready_timeout=10.0,
    force=False,
    clock=time.time,
):
    control_socket = Path(control_socket)
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(
        str(state_dir / "adb-watchdog.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(lock_fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run_watchdog_locked(
            control_socket=control_socket,
            registry_path=registry_path,
            state_dir=state_dir,
            adb_unit=adb_unit,
            adb_bin=adb_bin,
            systemctl_bin=systemctl_bin,
            sysfs_root=sysfs_root,
            missing_seconds=missing_seconds,
            retry_seconds=retry_seconds,
            begin_timeout=begin_timeout,
            ready_timeout=ready_timeout,
            force=force,
            clock=clock,
        )


def _run_watchdog_locked(
    *,
    control_socket,
    registry_path,
    state_dir,
    adb_unit,
    adb_bin,
    systemctl_bin,
    sysfs_root,
    missing_seconds,
    retry_seconds,
    begin_timeout,
    ready_timeout,
    force,
    clock,
):
    state_path = state_dir / "adb-watchdog-state.json"
    rig_serials = _monitored_rig_serials(registry_path)
    state = _load_state(state_path)
    now = float(clock())

    # 1. A begin whose response never arrived (lost reply or crash) is ended before anything else.
    if state.get("barrier") is not None and not state["barrier"]["confirmed"]:
        unreconciled = _reconcile_unconfirmed(control_socket, state_path, state)
        if unreconciled is not None:
            return unreconciled
    # 2. A restart audit that was not acknowledged is re-sent (same restart_id) before anything else.
    audit_block = _flush_pending_audit(control_socket, state_path, state)
    if audit_block is not None:
        return audit_block
    # 3. An interrupted owner rotation is reconciled before reading or restarting.
    rotate_block = _reconcile_rotate(control_socket, state_path, state)
    if rotate_block is not None:
        return rotate_block

    held = state.get("barrier")
    if held is not None:
        try:
            maint_status = rpc(
                control_socket,
                {"op": "maintenance", "args": {"action": "status", "owner": held["owner"]}},
                timeout=15,
            )
        except (OSError, ValueError, TimeoutError) as exc:
            print(f"adb-watchdog: maintenance status failed: {exc}", file=sys.stderr)
            return {
                "action": "barrier_held",
                "reason": "control_unavailable",
                "owner": held["owner"],
                "barrier_held": True,
                "exit_code": 1,
            }
        if not maint_status.get("active"):
            state["barrier"] = None
            state["retry_after"] = None
            _save_state(state_path, state)
        elif not maint_status.get("yours"):
            state["barrier"] = None
            state["retry_after"] = None
            _save_state(state_path, state)
            return {
                "action": "barrier_failed",
                "code": "maintenance_not_yours",
                "unit": adb_unit,
                "exit_code": 1,
            }
        elif not maint_status.get("drained"):
            return {
                "action": "barrier_held",
                "reason": "drain_pending",
                "owner": held["owner"],
                "barrier_held": True,
                "exit_code": 1,
            }
        else:
            owner = held["owner"]
            expected_ready = set(held["expected_ready"])
            expected_present = set(held["expected_present"])
            passed, ready_after, _ = _check_ready(
                systemctl_bin, adb_unit, adb_bin, rig_serials, expected_ready, expected_present
            )
            if passed:
                end_status = _end_barrier(control_socket, owner)
                if end_status == "ended":
                    state["barrier"] = None
                    state["missing_since"] = {}
                    state["retry_after"] = None
                    state["last_ready_rig"] = sorted(ready_after)
                    _save_state(state_path, state)
                    print(
                        f"adb-watchdog: recovery checks passed; released barrier owner={owner} "
                        f"ready_after={sorted(ready_after)}",
                        file=sys.stderr,
                    )
                    return {
                        "action": "recovered",
                        "unit": adb_unit,
                        "ready_after": sorted(ready_after),
                        "exit_code": 0,
                    }
                if end_status == "not_yours":
                    state["barrier"] = None
                    _save_state(state_path, state)
                    return {
                        "action": "barrier_failed",
                        "code": "maintenance_not_yours",
                        "unit": adb_unit,
                        "exit_code": 1,
                    }
                return {
                    "action": "barrier_held",
                    "reason": "end_barrier_failed",
                    "owner": owner,
                    "barrier_held": True,
                    "exit_code": 1,
                }
            retry_after = state.get("retry_after")
            if not force and retry_after is not None and now < retry_after:
                return {
                    "action": "barrier_held",
                    "reason": "recovery_pending",
                    "owner": owner,
                    "barrier_held": True,
                    "retry_after": retry_after,
                    "missing_ready": sorted(expected_ready - ready_after),
                    "exit_code": 1,
                }
            owner, rot_block = _rotate_for_restart(control_socket, state_path, state, adb_unit)
            if rot_block is not None:
                return rot_block
            old_pid, new_pid, outcome, ready_after, audit_block = _restart_and_verify(
                control_socket=control_socket,
                state_path=state_path,
                state=state,
                owner=owner,
                adb_unit=adb_unit,
                adb_bin=adb_bin,
                systemctl_bin=systemctl_bin,
                rig_serials=rig_serials,
                expected_ready=expected_ready,
                expected_present=expected_present,
                overdue=sorted(expected_ready - ready_after),
                reason=held["reason"],
                ready_timeout=ready_timeout,
            )
            return _finish_outcome(
                control_socket=control_socket,
                state_path=state_path,
                state=state,
                owner=owner,
                adb_unit=adb_unit,
                old_pid=old_pid,
                new_pid=new_pid,
                outcome=outcome,
                ready_after=ready_after,
                expected_ready=expected_ready,
                overdue=sorted(expected_ready - ready_after),
                now=now,
                retry_seconds=retry_seconds,
                audit_block=audit_block,
            )

    active_state = _unit_active_state(systemctl_bin, adb_unit)
    if active_state is None:
        # Unknown is not active: never run `adb` (it would start an unmanaged server) or begin.
        return {
            "action": "error",
            "reason": "unit_state_unknown",
            "unit": adb_unit,
            "exit_code": 1,
        }
    unit_failed = active_state == "failed"

    sysfs_ok = True
    try:
        _, usb_serials = usb_adb_serials(sysfs_root, rig_serials)
    except (OSError, ValueError) as exc:
        print(f"adb-watchdog: sysfs read failed: {exc}", file=sys.stderr)
        sysfs_ok = False
        usb_serials = set()

    if not sysfs_ok and not force and not unit_failed:
        return {"action": "noop", "reason": "sysfs_unavailable", "exit_code": 0}

    if active_state == "active":
        adb_ok, parsed_adb, ready_before = _read_adb_devices(adb_bin)
    else:
        adb_ok, parsed_adb, ready_before = False, {}, set()

    ready_rig_before = ready_before & rig_serials
    if adb_ok:
        state["last_ready_rig"] = sorted(ready_rig_before)
    missing_now = usb_serials - set(parsed_adb) if adb_ok else set(usb_serials)

    # Suppress only per-phone triggers. An unreadable ADB server still needs recovery.
    if adb_ok and sysfs_ok:
        suppressed = set(state["restart_suppressed"]) & missing_now
        state["restart_suppressed"] = sorted(suppressed)
        missing_now -= suppressed

    prior_missing = state["missing_since"]
    updated_missing = {s: prior_missing.get(s, now) for s in sorted(missing_now)}
    state["missing_since"] = updated_missing
    overdue = sorted(s for s, since in updated_missing.items() if now - since > missing_seconds)

    if not force and not unit_failed and not overdue:
        _save_state(state_path, state)
        return {
            "action": "noop",
            "reason": "healthy_or_under_threshold",
            "missing_since": updated_missing,
            "exit_code": 0,
        }
    if not force:
        retry_after = state.get("retry_after")
        if retry_after is not None and now < retry_after:
            _save_state(state_path, state)
            print(
                f"adb-watchdog: overdue={overdue} deferred until retry cooldown {retry_after}",
                file=sys.stderr,
            )
            return {
                "action": "deferred",
                "reason": "retry_cooldown",
                "retry_after": retry_after,
                "overdue": overdue,
                "exit_code": 0,
            }

    if adb_ok:
        expected_ready = ready_rig_before
        expected_present = set()
    else:
        expected_ready = set(state.get("last_ready_rig", [])) & usb_serials
        expected_present = usb_serials - set(state["restart_suppressed"])

    owner = _new_owner()
    if force:
        reason = "adb-watchdog:force"
    elif overdue:
        reason = f"adb-watchdog:missing={','.join(overdue)}"[:200]
    else:
        reason = "adb-watchdog:unit_failed"

    # Persist the intent first: a lost begin response or a crash leaves a reconcilable owner.
    state["barrier"] = {
        "owner": owner,
        "confirmed": False,
        "adb_unit": adb_unit,
        "expected_ready": sorted(expected_ready),
        "expected_present": sorted(expected_present),
        "overdue": overdue,
        "reason": reason,
    }
    _save_state(state_path, state)
    try:
        begin_resp = rpc(
            control_socket,
            {
                "op": "maintenance",
                "args": {
                    "action": "begin",
                    "timeout": begin_timeout,
                    "reason": reason,
                    "owner": owner,
                },
            },
            timeout=max(15.0, float(begin_timeout) + 5.0),
        )
    except (OSError, ValueError, TimeoutError) as exc:
        state["retry_after"] = now + retry_seconds
        _save_state(state_path, state)
        print(
            f"adb-watchdog: maintenance begin error ({exc}); retrying in {retry_seconds}s",
            file=sys.stderr,
        )
        unreconciled = _reconcile_unconfirmed(control_socket, state_path, state)
        return {
            "action": "barrier_failed",
            "code": "transport_error",
            "retry_after": state["retry_after"],
            "overdue": overdue,
            "barrier_unreconciled": unreconciled is not None,
            "exit_code": 1,
        }

    if "code" in begin_resp:
        # A broker refusal is definitive: the begin transaction left no barrier for this owner.
        code = begin_resp["code"]
        state["barrier"] = None
        state["retry_after"] = now + retry_seconds
        _save_state(state_path, state)
        print(
            f"adb-watchdog: maintenance begin refused ({code}); retrying in {retry_seconds}s",
            file=sys.stderr,
        )
        return {
            "action": "barrier_failed",
            "code": code,
            "retry_after": state["retry_after"],
            "overdue": overdue,
            "exit_code": 1,
        }

    state["barrier"]["confirmed"] = True
    _save_state(state_path, state)

    old_pid, new_pid, outcome, ready_after, audit_block = _restart_and_verify(
        control_socket=control_socket,
        state_path=state_path,
        state=state,
        owner=owner,
        adb_unit=adb_unit,
        adb_bin=adb_bin,
        systemctl_bin=systemctl_bin,
        rig_serials=rig_serials,
        expected_ready=expected_ready,
        expected_present=expected_present,
        overdue=overdue,
        reason=reason,
        ready_timeout=ready_timeout,
    )
    return _finish_outcome(
        control_socket=control_socket,
        state_path=state_path,
        state=state,
        owner=owner,
        adb_unit=adb_unit,
        old_pid=old_pid,
        new_pid=new_pid,
        outcome=outcome,
        ready_after=ready_after,
        expected_ready=expected_ready,
        overdue=overdue,
        now=now,
        retry_seconds=retry_seconds,
        audit_block=audit_block,
    )
