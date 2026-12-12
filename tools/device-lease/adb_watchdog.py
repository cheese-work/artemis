"""1-min shared-adb watchdog that restarts only inside the broker maintenance barrier."""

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
    adb_unit = raw.get("adb_unit")
    reason = raw.get("reason")
    return {
        "owner": owner,
        "adb_unit": adb_unit
        if isinstance(adb_unit, str) and adb_unit.strip()
        else DEFAULT_ADB_UNIT,
        "expected_ready": sorted(set(expected_ready)),
        "expected_present": sorted(set(expected_present)),
        "reason": reason if isinstance(reason, str) and reason.strip() else "adb-watchdog:recover",
    }


def _load_state(path):
    default = {"missing_since": {}, "retry_after": None, "last_ready_rig": [], "barrier": None}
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
    last_ready = data.get("last_ready_rig")
    if not isinstance(missing, dict):
        missing = {}
    clean_missing = {
        k: float(v) for k, v in missing.items() if isinstance(k, str) and type(v) in (int, float)
    }
    clean_retry = float(retry_after) if type(retry_after) in (int, float) else None
    clean_last_ready = (
        sorted({s for s in last_ready if isinstance(s, str) and s.strip()})
        if isinstance(last_ready, list)
        else []
    )
    return {
        "missing_since": clean_missing,
        "retry_after": clean_retry,
        "last_ready_rig": clean_last_ready,
        "barrier": _clean_barrier(data.get("barrier")),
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
            timeout=5,
        ).strip()
        pid = int(out)
        return pid if pid > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _unit_active_state(systemctl_bin, adb_unit):
    try:
        out = subprocess.check_output(
            [systemctl_bin, "--user", "show", adb_unit, "--property=ActiveState", "--value"],
            text=True,
            timeout=5,
        ).strip()
        return out or None
    except (OSError, ValueError, subprocess.SubprocessError):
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


def _check_ready(systemctl_bin, adb_unit, adb_bin, rig_serials, expected_ready, expected_present):
    active_state = _unit_active_state(systemctl_bin, adb_unit)
    if active_state not in {"active", None}:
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
            passed, ready_after, _ = _check_ready(
                systemctl_bin, adb_unit, adb_bin, rig_serials, expected_ready, expected_present
            )
            if passed:
                adb_ready = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        outcome = "restarted" if adb_ready else "restart_unready"

    record_code = None
    try:
        rec_resp = rpc(
            control_socket,
            {
                "op": "record-adb-restart",
                "args": {
                    "owner": owner,
                    "unit": adb_unit,
                    "old_pid": old_pid,
                    "new_pid": new_pid,
                    "missing_serials": overdue,
                    "outcome": outcome,
                    "reason": reason,
                },
            },
            timeout=15,
        )
        record_code = rec_resp.get("code")
    except (OSError, ValueError, TimeoutError) as exc:
        print(f"adb-watchdog: record-adb-restart failed: {exc}", file=sys.stderr)

    return old_pid, new_pid, outcome, ready_after, record_code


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
    record_code,
):
    if record_code == "maintenance_not_yours":
        state["barrier"] = None
        _save_state(state_path, state)
        return {
            "action": "barrier_failed",
            "code": "maintenance_not_yours",
            "unit": adb_unit,
            "overdue": overdue,
            "exit_code": 1,
        }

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
    state_path = state_dir / "adb-watchdog-state.json"
    rig_serials = _monitored_rig_serials(registry_path)
    state = _load_state(state_path)
    now = float(clock())

    held = state.get("barrier")
    if held is not None:
        try:
            maint_status = rpc(
                control_socket,
                {"op": "maintenance", "args": {"action": "status"}},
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
            old_pid, new_pid, outcome, ready_after, record_code = _restart_and_verify(
                control_socket=control_socket,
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
                record_code=record_code,
            )

    active_state = _unit_active_state(systemctl_bin, adb_unit)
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

    if active_state in {"active", None}:
        adb_ok, parsed_adb, ready_before = _read_adb_devices(adb_bin)
    else:
        adb_ok, parsed_adb, ready_before = False, {}, set()

    ready_rig_before = ready_before & rig_serials
    if adb_ok:
        state["last_ready_rig"] = sorted(ready_rig_before)
    missing_now = usb_serials - set(parsed_adb) if adb_ok else set(usb_serials)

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
        expected_present = set(usb_serials)

    owner = f"adb-watchdog-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    if force:
        reason = "adb-watchdog:force"
    elif overdue:
        reason = f"adb-watchdog:missing={','.join(overdue)}"[:200]
    else:
        reason = "adb-watchdog:unit_failed"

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
        return {
            "action": "barrier_failed",
            "code": "transport_error",
            "retry_after": state["retry_after"],
            "overdue": overdue,
            "exit_code": 1,
        }

    if "code" in begin_resp:
        code = begin_resp["code"]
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

    state["barrier"] = {
        "owner": owner,
        "adb_unit": adb_unit,
        "expected_ready": sorted(expected_ready),
        "expected_present": sorted(expected_present),
        "reason": reason,
    }
    _save_state(state_path, state)

    old_pid, new_pid, outcome, ready_after, record_code = _restart_and_verify(
        control_socket=control_socket,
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
        record_code=record_code,
    )
