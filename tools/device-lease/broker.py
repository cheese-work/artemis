"""DLP-1 broker domain. SQLite only; no device, network or Multica I/O.

The owner supplies a trusted admission snapshot (canonical id -> endpoint).
Inventory alone never admits a device. This is separate from the legacy
CHE-2099 authority until its explicitly approved migration/cutover.
"""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import threading
import uuid

import audit

from registry import AdmissionSnapshot, Device, DeviceRegistry

from device_lease import canonical_ids, write_transaction


_DDL = (
    "CREATE TABLE IF NOT EXISTS broker_authority ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), name TEXT NOT NULL, "
    "generation INTEGER NOT NULL, state TEXT NOT NULL, fenced INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_groups ("
    "lease_id TEXT PRIMARY KEY, principal TEXT NOT NULL, run_id TEXT NOT NULL, "
    "purpose TEXT NOT NULL, started_at REAL NOT NULL, expires_at REAL NOT NULL, "
    "ttl INTEGER NOT NULL, hard_deadline REAL NOT NULL, state TEXT NOT NULL, "
    "recovery_owner TEXT, ops_issue TEXT)",
    "CREATE TABLE IF NOT EXISTS broker_devices ("
    "lease_id TEXT NOT NULL, device_id TEXT NOT NULL, endpoint TEXT NOT NULL, "
    "restricted INTEGER NOT NULL, space_epoch INTEGER, PRIMARY KEY(lease_id, device_id))",
    "CREATE TABLE IF NOT EXISTS broker_runs ("
    "principal TEXT NOT NULL, run_id TEXT NOT NULL, started_at REAL NOT NULL, "
    "hard_deadline REAL NOT NULL, PRIMARY KEY(principal, run_id))",
    "CREATE TABLE IF NOT EXISTS broker_requests ("
    "principal TEXT NOT NULL, run_id TEXT NOT NULL, key TEXT NOT NULL, "
    "fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(principal, run_id, key))",
    "CREATE TABLE IF NOT EXISTS broker_decisions ("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, entry TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_tickets ("
    "ticket_id TEXT PRIMARY KEY, principal TEXT NOT NULL, agent_id TEXT NOT NULL, "
    "issue_id TEXT NOT NULL, pool TEXT NOT NULL, device_id TEXT, count INTEGER NOT NULL, "
    "ttl INTEGER NOT NULL, position INTEGER NOT NULL, state TEXT NOT NULL, "
    "reserved TEXT NOT NULL DEFAULT '[]', offer_sequence INTEGER NOT NULL DEFAULT 0, "
    "offer_expires_at REAL, missed_offers INTEGER NOT NULL DEFAULT 0)",
    "CREATE UNIQUE INDEX IF NOT EXISTS broker_open_issue ON broker_tickets(issue_id) "
    "WHERE state IN ('queued','offered')",
    "CREATE TABLE IF NOT EXISTS broker_bindings (lease_id TEXT PRIMARY KEY, "
    "binding TEXT NOT NULL, heartbeat_mono REAL NOT NULL, expiry_mono REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_reconcile (lease_id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS broker_ticket_wait (ticket_id TEXT PRIMARY KEY, "
    "purpose TEXT NOT NULL, last_activity REAL NOT NULL, binding TEXT)",
    "CREATE TABLE IF NOT EXISTS broker_parked_runs (ticket_id TEXT NOT NULL, run_id TEXT NOT NULL, "
    "PRIMARY KEY(ticket_id, run_id))",
    "CREATE TABLE IF NOT EXISTS broker_claim_latency (ticket_id TEXT PRIMARY KEY, "
    "offer_sequence INTEGER NOT NULL, readback_at REAL NOT NULL, claimed_at REAL NOT NULL, "
    "latency_seconds REAL NOT NULL, run_id TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_offer_clock (ticket_id TEXT PRIMARY KEY, expires_mono REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_context (lease_id TEXT PRIMARY KEY, agent TEXT NOT NULL, issue TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, lease_id TEXT NOT NULL, change TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_verifications (lease_id TEXT PRIMARY KEY, verifier TEXT NOT NULL, evidence TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_recovery_deadlines (lease_id TEXT PRIMARY KEY, deadline_mono REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_ticket_origins (ticket_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_access (lease_id TEXT PRIMARY KEY, phase TEXT NOT NULL, startup TEXT)",
    "CREATE TABLE IF NOT EXISTS broker_startup_tickets (ticket_id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS broker_launches (lease_id TEXT PRIMARY KEY, "
    "generation INTEGER NOT NULL, grant_ref TEXT NOT NULL, state TEXT NOT NULL, "
    "journal TEXT, identity TEXT, UNIQUE(generation,grant_ref))",
    "CREATE TABLE IF NOT EXISTS broker_avd_work (lease_id TEXT PRIMARY KEY, "
    "grant TEXT NOT NULL, lock_path TEXT NOT NULL, owner TEXT NOT NULL, peer TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_device_usage (device_id TEXT PRIMARY KEY, last_used_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS broker_ticket_filters (ticket_id TEXT PRIMARY KEY, model TEXT, api INTEGER)",
    "CREATE TABLE IF NOT EXISTS broker_claim_grants (lease_id TEXT NOT NULL, device_id TEXT NOT NULL, "
    "agent_id TEXT NOT NULL, issue_id TEXT NOT NULL, run_id TEXT NOT NULL, reference TEXT NOT NULL, "
    "granted_at REAL NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(lease_id, device_id))",
    "CREATE TABLE IF NOT EXISTS broker_snapshots (lease_id TEXT NOT NULL, device_id TEXT NOT NULL, "
    "captured_at REAL NOT NULL, snapshot TEXT NOT NULL, PRIMARY KEY(lease_id, device_id))",
    "CREATE TABLE IF NOT EXISTS broker_run_identity (lease_id TEXT PRIMARY KEY, "
    "pid INTEGER NOT NULL, process_start TEXT NOT NULL, boot_id TEXT NOT NULL, "
    "captured_at REAL NOT NULL, autoclean_scoped INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS broker_fence_steps ("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, lease_id TEXT NOT NULL, recorded_at REAL NOT NULL, "
    "step TEXT NOT NULL, result TEXT NOT NULL, check_name TEXT, details TEXT)",
    "CREATE TABLE IF NOT EXISTS broker_snapshot_clocks (lease_id TEXT NOT NULL, "
    "device_id TEXT NOT NULL, sample_host_time REAL NOT NULL, grant_host_time REAL NOT NULL, "
    "device_epoch INTEGER NOT NULL, device_tz TEXT NOT NULL, "
    "device_boot_id TEXT NOT NULL, last_time_change_clock INTEGER NOT NULL, "
    "last_time_change_realtime TEXT NOT NULL, PRIMARY KEY(lease_id, device_id))",
    "CREATE TABLE IF NOT EXISTS broker_maintenance ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), active INTEGER NOT NULL, "
    "updated_at REAL NOT NULL, reason TEXT, owner TEXT)",
)

_SNAPSHOT_SETTINGS = frozenset(
    {
        "airplane_mode_on",
        "wifi_on",
        "stay_on_while_plugged_in",
        "screen_brightness",
        "screen_off_timeout",
        "auto_time",
        "adb_enabled",
    }
)
_SNAPSHOT_SETTING_RE = re.compile(r"-?\d+(?:\.\d+)?")
_SNAPSHOT_SIGNER_RE = re.compile(r"[0-9a-f]{64}(?:,[0-9a-f]{64})*")
_SNAPSHOT_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    subprocess.SubprocessError,
    TypeError,
    KeyError,
    IndexError,
)


def is_device_autoclean_scoped(device, *, pool, binding, starting=False):
    return (
        not starting
        and pool == "rig"
        and isinstance(binding, dict)
        and binding.get("mode") in {"local", "managed"}
        and device is not None
        and device.kind == "physical"
        and device.pool == "rig"
        and not device.restricted
    )


def is_autoclean_scoped(group, registry):
    if not isinstance(group, dict) or group.get("startup") is not None:
        return False
    if group.get("recovery_owner") is not None:
        return False
    if "pool" in group and group["pool"] != "rig":
        return False
    binding = group.get("binding")
    if not isinstance(binding, dict) or binding.get("mode") not in {"local", "managed"}:
        return False
    devices = group.get("devices") or []
    if not devices:
        return False
    for item in devices:
        if item.get("restricted"):
            return False
        device = registry.resolve(item.get("device_id"))
        if device is None or device.kind != "physical" or device.pool != "rig" or device.restricted:
            return False
    return True


def validate_snapshot(snapshot):
    if not isinstance(snapshot, dict) or set(snapshot) != {
        "packages",
        "settings",
        "account_count",
        "forwards",
    }:
        raise ValueError("incomplete snapshot")
    packages = snapshot["packages"]
    if not isinstance(packages, dict):
        raise ValueError("invalid packages snapshot")
    for pkg, info in packages.items():
        if (
            not isinstance(pkg, str)
            or not pkg.strip()
            or not isinstance(info, dict)
            or set(info) != {"versionCode", "firstInstallTime", "lastUpdateTime", "signer"}
            or type(info["versionCode"]) is not int
            or info["versionCode"] < 0
            or not isinstance(info["signer"], str)
            or not _SNAPSHOT_SIGNER_RE.fullmatch(info["signer"])
        ):
            raise ValueError("invalid package entry in snapshot")
        for key in ("firstInstallTime", "lastUpdateTime"):
            if not isinstance(info[key], str):
                raise ValueError("invalid package timestamp")
            datetime.strptime(info[key], "%Y-%m-%d %H:%M:%S")
    settings = snapshot["settings"]
    if not isinstance(settings, dict) or set(settings) != _SNAPSHOT_SETTINGS:
        raise ValueError("invalid settings snapshot")
    for value in settings.values():
        if value is not None and (
            not isinstance(value, str) or not _SNAPSHOT_SETTING_RE.fullmatch(value)
        ):
            raise ValueError("invalid setting value in snapshot")
    if type(snapshot["account_count"]) is not int or snapshot["account_count"] < 0:
        raise ValueError("invalid account_count in snapshot")
    forwards = snapshot["forwards"]
    if not isinstance(forwards, dict) or set(forwards) != {"forward", "reverse"}:
        raise ValueError("invalid forwards snapshot")
    for mapping in forwards.values():
        if not isinstance(mapping, dict) or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            for k, v in mapping.items()
        ):
            raise ValueError("invalid forward entry in snapshot")


def process_identity(pid):
    """Linux process identity, including zombie rejection. Never called under a writer lock."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] in {"Z", "X"}:
        raise ProcessLookupError(pid)
    return {
        "mode": "local",
        "pid": pid,
        "process_start": fields[19],
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }


def local_run_alive(binding):
    try:
        observed = process_identity(binding["pid"])
        return all(observed[k] == binding[k] for k in observed)
    except (OSError, ValueError, IndexError):
        return False


def run_root_liveness(identity, *, proc_dir=Path("/proc")):
    """Classify a pinned run root as 'ended', 'alive', or 'unknown'.

    Reads /proc directly without conflating read/parse errors with 'ended'.
    """
    if (
        not isinstance(identity, dict)
        or type(identity.get("pid")) is not int
        or identity["pid"] < 1
        or not isinstance(identity.get("process_start"), str)
        or not identity["process_start"].strip()
        or not isinstance(identity.get("boot_id"), str)
        or not identity["boot_id"].strip()
    ):
        return "unknown"
    proc_root = Path(proc_dir)
    try:
        current_boot_id = (
            (proc_root / "sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        )
    except (OSError, UnicodeError):
        return "unknown"
    if not current_boot_id:
        return "unknown"
    if current_boot_id != identity["boot_id"]:
        return "ended"
    try:
        stat_text = (proc_root / str(identity["pid"]) / "stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return "ended"
    except (OSError, UnicodeError):
        return "unknown"
    if ")" not in stat_text:
        return "unknown"
    fields = stat_text.rsplit(")", 1)[1].split()
    if (
        len(fields) < 20
        or len(fields[0]) != 1
        or not fields[0].isalpha()
        or not fields[19].isdigit()
    ):
        return "unknown"
    if fields[0] in {"Z", "X"}:
        return "ended"
    if fields[19] != identity["process_start"]:
        return "ended"
    return "alive"


class Refused(Exception):
    def __init__(self, code, **details):
        self.code, self.details = code, details
        super().__init__(code)


class Broker:
    def __init__(
        self,
        db_path,
        registry,
        *,
        admitted=None,
        clock=time.time,
        boundary=lambda name: None,
        conflicting_waiter=lambda conn, ids: False,
        monotonic=time.monotonic,
        run_probe=local_run_alive,
        managed_runs=None,
        admission_sources=None,
        recovery_io=None,
        recovery_owner=None,
        ops_issue=None,
        admission_guard=nullcontext,
        admission_snapshot=None,
        startup_snapshot=None,
        startup_io=None,
        avd_grants=dict,
        snapshot_io=None,
        proc_dir=Path("/proc"),
        authority_name="broker",
        authority_generation=1,
        leader_id="5cd75ce5-d323-4004-9779-7e2ccf16bde4",
    ):
        self.db_path = Path(db_path)
        self.registry = registry
        self.admitted = dict(admitted or {})
        self.clock, self.boundary = clock, boundary
        # Optional additional pure SQL conflicts, alongside this broker's durable queue.
        self.conflicting_waiter = conflicting_waiter
        self.draining = False
        self._text(authority_name)
        if type(authority_generation) is not int or authority_generation < 1:
            raise Refused("invalid_request")
        self.authority_name, self.authority_generation = authority_name, authority_generation
        self.monotonic, self.run_probe = monotonic, run_probe
        self.managed_runs = managed_runs
        self._last_clock = None
        self.admission_sources = dict(admission_sources or {})
        self._admission = threading.local()
        self.recovery_io = recovery_io
        self.recovery_owner = recovery_owner
        self.ops_issue = ops_issue
        self._text(leader_id)
        self.leader_id = leader_id
        # The owner supplies one guard shared with claim writers; never a client option.
        self.admission_guard = admission_guard
        # Optional trusted reader of fresh readiness/grants, re-read on every decision.
        self.admission_snapshot = admission_snapshot
        self.startup_snapshot = startup_snapshot
        self.startup_io = startup_io
        self.avd_grants = avd_grants
        self.snapshot_io = snapshot_io
        self.proc_dir = Path(proc_dir)
        if recovery_io is not None:
            self._text(recovery_owner, ops_issue)

    @staticmethod
    def _authority(conn):
        return dict(conn.execute("SELECT * FROM broker_authority WHERE singleton=1").fetchone())

    def _require_authority(self, conn):
        authority = self._authority(conn)
        if (authority["name"], authority["generation"]) != (
            self.authority_name,
            self.authority_generation,
        ):
            raise Refused("authority_stale")
        if authority["state"] != "enabled" or self.draining:
            raise Refused("draining")

    def _require_authority_if_present(self, conn):
        row = conn.execute("SELECT * FROM broker_authority WHERE singleton=1").fetchone()
        if row is not None:
            authority = dict(row)
            if (authority["name"], authority["generation"]) != (
                self.authority_name,
                self.authority_generation,
            ):
                raise Refused("authority_stale")
            if authority["state"] != "enabled":
                raise Refused("draining")
        if self.draining:
            raise Refused("draining")

    def _owned(self, conn, lease_id, principal, run_id):
        group = self._view(conn, lease_id)
        if (group["holder"], group["run_id"]) != (principal, run_id):
            raise Refused("lease_not_yours")
        return group

    def status(self, *, lease_id, principal, run_id):
        with self.decision("status", locals()) as (conn, now, entry):
            self._text(lease_id, principal, run_id)
            self._expire(conn, now)
            return self._decide(entry, self._owned(conn, lease_id, principal, run_id))

    def renew(self, *, lease_id, principal, run_id, ttl=1800, idempotency_key):
        with self.decision("renew", locals()) as (conn, now, entry):
            self._require_authority(conn)
            self._text(lease_id, principal, run_id, idempotency_key)
            self._ttl(ttl)
            fingerprint = json.dumps(["renew", lease_id, ttl])
            self._expire(conn, now)
            group = self._owned(conn, lease_id, principal, run_id)
            if group["access_phase"] != "work" or group["startup"] is not None:
                raise Refused("access_phase_denied")
            replay = self._replay(conn, principal, run_id, idempotency_key, fingerprint)
            if replay is not None:
                return self._decide(entry, replay)
            if now >= group["expires_at"]:
                raise Refused("lease_expired")
            if group["state"] != "active":
                raise Refused("lease_not_active")
            if self.draining:
                raise Refused("draining")
            if self._maintenance_active(conn):
                raise Refused("maintenance")
            if self._admission.unavailable or not self._admission.audit_ok:
                raise Refused("admission_unavailable")
            if group["expires_at"] - now > group["ttl"] / 3:
                raise Refused("renew_too_early")
            ids = [d["device_id"] for d in group["devices"]]
            if any(self.registry.resolve(d) is None for d in ids):
                raise Refused("device_unknown")
            maximum = 1800 if any(self.registry.resolve(d).pool == "root" for d in ids) else 3600
            self._ttl(ttl, maximum)
            entry["snapshot"]["conflicting_waiter"] = bool(
                self.conflicting_waiter(conn, frozenset(ids))
                or any(
                    set(ids) & set(self._ticket_candidates(conn, t)) for t in self._tickets(conn)
                )
            )
            if entry["snapshot"]["conflicting_waiter"]:
                raise Refused("conflicting_waiter")
            expiry = min(now + ttl, group["hard_deadline"])
            if group["grants"]:
                expiry = min(expiry, *(grant["expires_at"] for grant in group["grants"]))
                if expiry <= now:
                    raise Refused("lease_expired")
            conn.execute(
                "UPDATE broker_groups SET expires_at=?, ttl=? WHERE lease_id=?",
                (expiry, ttl, lease_id),
            )
            conn.execute(
                "UPDATE broker_bindings SET expiry_mono=? WHERE lease_id=?",
                (self._mono + expiry - now, lease_id),
            )
            self.boundary("renew:updated")
            response = self._view(conn, lease_id)
            self._event(conn, "renew", now, response)
            self._record(conn, principal, run_id, idempotency_key, fingerprint, response)
            self._decide(entry, response)
        self.boundary("renew:committed")
        return response

    def release(self, *, lease_id, principal, run_id):
        with self.decision("release", locals(), allow_audit_failure=True) as (conn, now, entry):
            self._text(lease_id, principal, run_id)
            self._expire(conn, now)
            group = self._owned(conn, lease_id, principal, run_id)
            if group["state"] == "active":
                self._event(conn, "release", now, group)
                conn.execute(
                    "UPDATE broker_groups SET state='fencing' WHERE lease_id=?", (lease_id,)
                )
            return self._decide(entry, self._view(conn, lease_id))

    def inventory(self):
        """Owner fleet readback: every registry device, eligibility reason and lease.

        Eligibility mirrors candidate selection (identity, restriction, fresh
        admission and endpoint mapping). It grants nothing; `claimed` reports an
        external Artemis/Android claim and `lease` the current non-released group.
        """
        with self.transaction(allow_audit_failure=True) as (conn, now):
            self._expire(conn, now)
            occupied = self._occupied(conn)
            devices = []
            for device in self.registry.devices():
                endpoint = self.admitted.get(device.device_id)
                if device.restricted:
                    reason = "restricted"
                elif not device.identity_confirmed:
                    reason = "identity_unconfirmed"
                elif endpoint is None:
                    reason = "not_admitted"
                elif self._canonical(endpoint) != device.device_id or not self.registry.eligible(
                    endpoint, "device"
                ):
                    reason = "endpoint_mismatch"
                else:
                    reason = None
                lease = None
                if device.device_id in occupied:
                    group = self._view(conn, occupied[device.device_id])
                    lease = {
                        k: group[k] for k in ("lease_id", "state", "holder", "run_id", "expires_at")
                    }
                devices.append(
                    {
                        "device_id": device.device_id,
                        "aliases": list(device.aliases),
                        "pool": device.pool,
                        "model": device.model,
                        "api": device.api,
                        "restricted": device.restricted,
                        "eligible": reason is None,
                        "reason": reason,
                        "claimed": device.device_id in self._admission.blocked
                        and not self._admission.unavailable,
                        "lease": lease,
                    }
                )
            return {
                "admission_available": not self._admission.unavailable and self._admission.audit_ok,
                "devices": devices,
            }

    def recovery(
        self,
        lease_id,
        expected,
        target,
        *,
        recovery_owner=None,
        ops_issue=None,
        check_name=None,
    ):
        """Trusted recovery-worker CAS, never a holder RPC. No automatic free path.

        Only the trusted recovery worker calls this after its actions succeed.
        Even 'verifying' is unavailable and cannot be client-freed.
        """
        with self.decision("recovery", locals(), allow_audit_failure=True) as (conn, now, entry):
            allowed = {("fencing", "cleaning"), ("cleaning", "verifying")}
            if check_name is not None:
                if target != "quarantine":
                    raise Refused("invalid_request")
                self._text(check_name)
            if target == "quarantine" and expected in {"fencing", "cleaning", "verifying"}:
                if not recovery_owner or not ops_issue:
                    raise Refused("recovery_owner_required")
                self._text(recovery_owner, ops_issue)
            elif (expected, target) not in allowed:
                raise Refused("invalid_transition")
            self._expire(conn, now)
            group = self._view(conn, lease_id)
            if group["state"] != expected:
                raise Refused("state_conflict")
            conn.execute(
                "UPDATE broker_groups SET state=?, recovery_owner=?, ops_issue=? WHERE lease_id=?",
                (target, recovery_owner, ops_issue, lease_id),
            )
            if check_name is not None:
                conn.execute(
                    "INSERT INTO broker_fence_steps("
                    "lease_id, recorded_at, step, result, check_name, details) "
                    "VALUES (?,?,?,?,?,?)",
                    (lease_id, now, check_name, "quarantine", check_name, None),
                )
            return self._decide(entry, self._view(conn, lease_id))

    def record_fence_step(
        self,
        lease_id,
        step,
        result,
        *,
        check_name=None,
        details=None,
        refresh_deadline=False,
    ):
        """Record a fence step/liveness observation and audit event; owner-only."""
        self._text(lease_id, step, result)
        if check_name is not None:
            self._text(check_name)
        with self.transaction(allow_audit_failure=True) as (conn, now):
            group = self._view(conn, lease_id)
            encoded_details = json.dumps(details, sort_keys=True) if details is not None else None
            conn.execute(
                "INSERT INTO broker_fence_steps("
                "lease_id, recorded_at, step, result, check_name, details) "
                "VALUES (?,?,?,?,?,?)",
                (lease_id, now, step, result, check_name, encoded_details),
            )
            if refresh_deadline:
                conn.execute(
                    "INSERT OR REPLACE INTO broker_recovery_deadlines VALUES (?,?)",
                    (lease_id, self._mono + 120),
                )
            audit_extra = {"step": step, "result": result}
            if check_name is not None:
                audit_extra["check_name"] = check_name
            if details is not None:
                audit_extra["details"] = details
            self._event(conn, "fence_step", now, group, **audit_extra)

    def run_root_liveness(self, identity):
        return run_root_liveness(identity, proc_dir=self.proc_dir)

    @staticmethod
    def _decide(entry, response):
        entry["broker"] = response
        return response

    @contextmanager
    def decision(self, operation, arguments, *, allow_audit_failure=False, prepare=None):
        """Journal the committed outcome and its inputs, never invoke the shadow."""
        with self.transaction(allow_audit_failure=allow_audit_failure, prepare=prepare) as (
            conn,
            now,
        ):
            # ponytail: full development snapshots; bound retention before live rollout.
            inventory = {d.device_id: asdict(d) for d in self.registry._aliases.values()}
            entry = {
                "version": 1,
                "time_ict": datetime.fromtimestamp(now, timezone(timedelta(hours=7))).strftime(
                    "%Y-%m-%d %H:%M:%S ICT"
                ),
                "operation": operation,
                "request": {k: v for k, v in arguments.items() if k != "self"},
                "snapshot": {
                    "now": now,
                    "draining": self.draining or self._authority(conn)["state"] != "enabled",
                    "maintenance": self._maintenance_active(conn),
                    "authority": self._authority(conn),
                    "caller_authority": [self.authority_name, self.authority_generation],
                    "tickets": [
                        self._ticket_view(conn, r[0])
                        for r in conn.execute(
                            "SELECT ticket_id FROM broker_tickets ORDER BY position"
                        )
                    ],
                    "blocked": sorted(self._admission.blocked),
                    "admission_unavailable": self._admission.unavailable
                    or not self._admission.audit_ok,
                    "reconcile": bool(
                        conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone()
                    ),
                    "admitted": dict(self.admitted),
                    "grants": dict(self._admission.grants),
                    "device_usage": self._usage(conn),
                    "inventory": list(inventory.values()),
                    "groups": [
                        self._view(conn, r[0])
                        for r in conn.execute(
                            "SELECT lease_id FROM broker_groups ORDER BY lease_id"
                        )
                    ],
                    "runs": [dict(r) for r in conn.execute("SELECT * FROM broker_runs")],
                    "requests": [dict(r) for r in conn.execute("SELECT * FROM broker_requests")],
                    "conflicting_waiter": False,
                },
            }
            try:
                yield conn, now, entry
            except Refused as exc:
                entry["broker"] = {"code": exc.code, **exc.details}
                raise
            finally:
                # Unexpected errors roll back both mutations and this journal entry.
                if "broker" in entry:
                    conn.execute(
                        "INSERT INTO broker_decisions(entry) VALUES (?)", (json.dumps(entry),)
                    )

    def restart(self):
        """Owner-only startup barrier, called after taking the daemon's exclusive lock."""
        with self.transaction(allow_audit_failure=True) as (conn, now):
            self._fence_all(conn)
            conn.execute(
                "UPDATE broker_recovery_deadlines SET deadline_mono=? WHERE lease_id NOT IN "
                "(SELECT lease_id FROM broker_access WHERE startup IS NOT NULL)",
                (self._mono + 120,),
            )
            conn.execute(
                "DELETE FROM broker_reconcile WHERE lease_id IN (SELECT g.lease_id "
                "FROM broker_groups g JOIN broker_access a USING (lease_id) "
                "WHERE g.state='verifying' AND a.startup IS NOT NULL)"
            )

    def _fence_all(self, conn):
        conn.execute(
            "INSERT OR IGNORE INTO broker_reconcile SELECT lease_id "
            "FROM broker_groups WHERE state != 'released' AND state != 'quarantine'"
        )
        conn.execute("UPDATE broker_groups SET state='fencing' WHERE state='active'")
        # Restart/clock discontinuity invalidates signals; FIFO and sequence numbers survive.
        conn.execute(
            "UPDATE broker_tickets SET state='queued', reserved='[]', "
            "offer_expires_at=NULL WHERE state='offered'"
        )
        conn.execute("DELETE FROM broker_offer_clock")

    def finish_reconcile(self, lease_id):
        """Recovery acknowledgment, not release verification and never a holder RPC."""
        with self.transaction(allow_audit_failure=True) as (conn, now):
            group = self._view(conn, lease_id)
            if group["state"] not in {"verifying", "quarantine", "released"}:
                raise Refused("reconcile_incomplete")
            conn.execute("DELETE FROM broker_reconcile WHERE lease_id=?", (lease_id,))

    def heartbeat(self, *, lease_id, principal, run_id):
        self._text(lease_id, principal, run_id)
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            group = self._owned(conn, lease_id, principal, run_id)
            if group["state"] != "active":
                raise Refused("lease_not_active")
            conn.execute(
                "UPDATE broker_bindings SET heartbeat_mono=? WHERE lease_id=?",
                (self._mono, lease_id),
            )
            return self._view(conn, lease_id)

    def maintain(self):
        """Periodic foreground maintenance; fencing records never free ownership."""
        with self.transaction(allow_audit_failure=True) as (conn, now):
            self._expire(conn, now)
        if self.recovery_io is not None:
            from recovery import recover_pending

            recover_pending(self)

    def _maintenance(self, conn, now, observations, startup_faults):
        self._mono = self.monotonic()
        if self._last_clock is not None:
            wall, mono = self._last_clock
            if self._mono < mono or abs((now - wall) - (self._mono - mono)) > 5:
                self._fence_all(conn)
        for lease_id, reason in startup_faults.items():
            if conn.execute(
                "UPDATE broker_groups SET state='fencing' WHERE lease_id=? AND state='active'",
                (lease_id,),
            ).rowcount:
                self._event(conn, "startup_fence", now, self._view(conn, lease_id), reason=reason)
        # Legacy queued tickets receive an initial activity sample on first upgrade.
        conn.execute(
            "INSERT OR IGNORE INTO broker_ticket_wait SELECT ticket_id, issue_id, ?, NULL "
            "FROM broker_tickets WHERE state IN ('queued','offered')",
            (now,),
        )
        for row in conn.execute(
            "SELECT ticket_id, binding FROM broker_ticket_wait WHERE binding IS NOT NULL"
        ):
            if observations.get((row["ticket_id"], row["binding"])) is False:
                self._park_binding(conn, row["ticket_id"], json.loads(row["binding"])["run_id"])
        for row in conn.execute("SELECT * FROM broker_bindings"):
            binding = json.loads(row["binding"])
            dead = (
                binding["mode"] in {"local", "managed"}
                and observations.get((row["lease_id"], row["binding"])) is False
            )
            suspect = binding["mode"] == "remote" and self._mono - row["heartbeat_mono"] >= 90
            if dead or suspect or self._mono >= row["expiry_mono"]:
                group = self._view(conn, row["lease_id"])
                if group["state"] == "active":
                    self._event(
                        conn,
                        "expire" if self._mono >= row["expiry_mono"] else "suspect",
                        now,
                        group,
                    )
                conn.execute(
                    "UPDATE broker_groups SET state='fencing' WHERE lease_id=? AND state='active'",
                    (row["lease_id"],),
                )

    @contextmanager
    def transaction(self, *, allow_audit_failure=False, prepare=None):
        with self.admission_guard():
            with self._transaction(
                allow_audit_failure=allow_audit_failure, prepare=prepare
            ) as value:
                yield value

    @contextmanager
    def _transaction(self, *, allow_audit_failure=False, prepare=None):
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_schema(conn)
            self._admission.audit_ok = True
            try:
                audit.flush(self.db_path)
            except (OSError, RuntimeError, UnicodeError):
                self._admission.audit_ok = False
            # Trusted readers only. Failure/unknown identity closes admission; no stale cache.
            blocked = set()
            self._admission.artemis = set()
            self._admission.grants = {}
            self._admission.unavailable = (
                not {"artemis", "android"} <= self.admission_sources.keys()
                or self.admission_guard is nullcontext
            )
            if self.admission_snapshot is not None:
                # Stale or failed readiness admits nothing; no cached snapshot survives.
                try:
                    snapshot = self.admission_snapshot()
                    if isinstance(snapshot, AdmissionSnapshot):
                        self._admission.grants = snapshot.grants
                        snapshot = snapshot.endpoints
                    if not isinstance(snapshot, dict) or any(
                        not isinstance(k, str) or not isinstance(v, str)
                        for k, v in snapshot.items()
                    ):
                        raise ValueError("invalid admission snapshot")
                    self.admitted = dict(snapshot)
                except Exception:
                    self.admitted = {}
                    self._admission.grants = {}
                    self._admission.unavailable = True
            try:
                for source, reader in self.admission_sources.items():
                    aliases = reader()
                    if not isinstance(aliases, (list, tuple, set, frozenset)):
                        raise ValueError("invalid claim snapshot")
                    for alias in aliases:
                        canonical = self._canonical(alias)
                        if canonical is None:
                            raise ValueError("unknown claim identity")
                        blocked.add(canonical)
                        if source != "android":
                            self._admission.artemis.add(canonical)
            except Exception:
                self._admission.unavailable = True
            if self._admission.unavailable:
                blocked = set(self.admitted)
            self._admission.blocked = blocked
            self._admission.startup = None
            self._admission.avd_grants = {}
            if self.startup_snapshot is not None:
                try:
                    self._admission.startup = self.startup_snapshot()
                except Exception:
                    pass  # Startup closes independently of physical-device readiness.
                try:
                    self._admission.avd_grants = self.avd_grants()
                except (OSError, ValueError):
                    pass
            # Process and boot-id reads happen before BEGIN IMMEDIATE, never under its lock.
            observations = {}
            for row in conn.execute(
                "SELECT b.* FROM broker_bindings b JOIN broker_groups g "
                "ON b.lease_id=g.lease_id WHERE g.state='active'"
            ).fetchall():
                binding = json.loads(row["binding"])
                if binding["mode"] in {"local", "managed"}:
                    observations[row["lease_id"], row["binding"]] = self._run_alive(binding)
            for row in conn.execute(
                "SELECT w.ticket_id, w.binding FROM broker_ticket_wait w JOIN broker_tickets t "
                "ON w.ticket_id=t.ticket_id WHERE t.state IN ('queued','offered') AND w.binding IS NOT NULL"
            ).fetchall():
                binding = json.loads(row["binding"])
                if binding["mode"] in {"local", "managed"}:
                    observations[row["ticket_id"], row["binding"]] = self._run_alive(binding)
            from startup import active_faults

            startup_faults = active_faults(self, conn, observations)
            if prepare is not None:
                prepare(conn)
            try:
                with write_transaction(conn, self.clock, refusals=(Refused,)) as value:
                    conn.execute(
                        "INSERT OR IGNORE INTO broker_authority VALUES (1,'broker',1,'enabled',0)"
                    )
                    before = self._audit_snapshot(conn)
                    try:
                        self._maintenance(conn, value[1], observations, startup_faults)
                        yield value
                    finally:
                        self._audit_changes(conn, value[1], before)
            except Refused:
                # Refusals commit maintenance; interruptions must retain the old clock sample.
                self._last_clock = value[1], self._mono
                raise
            else:
                self._last_clock = value[1], self._mono
        finally:
            conn.close()
            # Includes committed maintenance on a domain refusal; rolled-back events vanish.
            try:
                audit.flush(self.db_path)
            except (OSError, RuntimeError, UnicodeError):
                if not allow_audit_failure:
                    raise

    @staticmethod
    def _audit_snapshot(conn):
        return (
            {r["lease_id"]: dict(r) for r in conn.execute("SELECT * FROM broker_groups")},
            {r["ticket_id"]: dict(r) for r in conn.execute("SELECT * FROM broker_tickets")},
        )

    @staticmethod
    def _ensure_schema(conn):
        for statement in _DDL:
            conn.execute(statement)

    def ensure_schema(self):
        with self.admission_guard(), sqlite3.connect(self.db_path) as conn:
            self._ensure_schema(conn)

    def _event(self, conn, event, now, group, **details):
        context = conn.execute(
            "SELECT agent, issue FROM broker_context WHERE lease_id=?", (group["lease_id"],)
        ).fetchone()
        audit.enqueue(
            conn,
            event,
            now,
            agent=context["agent"] if context else group["holder"],
            issue=context["issue"] if context else group["purpose"],
            run_id=group["run_id"],
            devices=[d["device_id"] for d in group["devices"]],
            lease_id=group["lease_id"],
            **details,
        )

    def _audit_changes(self, conn, now, before):
        groups, tickets = self._audit_snapshot(conn)
        names = {
            "fencing": "fence",
            "cleaning": "cleanup",
            "verifying": "verify_pending",
            "released": "verify",
            "quarantine": "quarantine",
        }
        for key, row in groups.items():
            old = before[0].get(key)
            event = (
                "acquire"
                if old is None
                else names.get(row["state"])
                if old["state"] != row["state"]
                else None
            )
            if event:
                if row["state"] == "released":
                    self._used(
                        conn, now, [d["device_id"] for d in self._view(conn, key)["devices"]]
                    )
                if row["state"] == "fencing":
                    binding = conn.execute(
                        "SELECT expiry_mono,heartbeat_mono,binding FROM broker_bindings WHERE lease_id=?",
                        (key,),
                    ).fetchone()
                    start = min(self._mono, binding[0]) if binding else self._mono
                    if binding and json.loads(binding[2])["mode"] == "remote":
                        start = min(start, binding[1] + 90)
                    conn.execute(
                        "INSERT OR REPLACE INTO broker_recovery_deadlines VALUES (?,?)",
                        (key, start + 120),
                    )
                extra = {}
                if row["state"] == "quarantine":
                    check_row = conn.execute(
                        "SELECT check_name FROM broker_fence_steps "
                        "WHERE lease_id=? AND check_name IS NOT NULL ORDER BY seq DESC LIMIT 1",
                        (key,),
                    ).fetchone()
                    if check_row is not None:
                        extra["check_name"] = check_row[0]
                self._event(
                    conn,
                    event,
                    now,
                    self._view(conn, key),
                    recovery_owner=row["recovery_owner"],
                    ops_issue=row["ops_issue"],
                    **extra,
                )
        for key, row in tickets.items():
            old = before[1].get(key)
            if old != row:
                origin = conn.execute(
                    "SELECT run_id FROM broker_ticket_origins WHERE ticket_id=?", (key,)
                ).fetchone()
                audit.enqueue(
                    conn,
                    "offer" if row["state"] == "offered" else "ticket",
                    now,
                    agent=row["agent_id"],
                    run_id=origin[0] if origin else "legacy-unknown",
                    issue=row["issue_id"],
                    devices=json.loads(row["reserved"]) or self._ticket_candidates(conn, row),
                    ticket_id=key,
                    state=row["state"],
                    sequence=row["offer_sequence"],
                )

    def record_change(self, *, lease_id, principal, run_id, change):
        """Owner records the undo intent BEFORE mutation; no arbitrary command strings."""
        from recovery import validate_app_change_sequence, validate_change

        validate_change(change)
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            group = self._owned(conn, lease_id, principal, run_id)
            if group["state"] != "active":
                raise Refused("lease_not_active")
            if group["access_phase"] != "work":
                raise Refused("access_phase_denied")
            if change["device_id"] not in {d["device_id"] for d in group["devices"]}:
                raise Refused("device_not_yours")
            if change["kind"] in {"app", "app_preserve"}:
                existing = [
                    json.loads(r[0])
                    for r in conn.execute(
                        "SELECT change FROM broker_changes WHERE lease_id=? ORDER BY seq",
                        (lease_id,),
                    ).fetchall()
                ]
                validate_app_change_sequence(existing, change)
            conn.execute(
                "INSERT INTO broker_changes(lease_id,change) VALUES (?,?)",
                (lease_id, json.dumps(change)),
            )
            self._event(conn, "change", now, group, kind=change["kind"])
            return {"recorded": True}

    def verify_release(self, lease_id, *, verifier, evidence, passed):
        """Trusted leader entry point, deliberately absent from holder RPC/CLI."""
        self._text(verifier, evidence)
        if verifier != self.leader_id:
            raise Refused("leader_required")
        if type(passed) is not bool:
            raise Refused("invalid_request")
        with self.transaction() as (conn, now):
            group = self._view(conn, lease_id)
            if group["state"] != "verifying":
                raise Refused("state_conflict")
            if group["startup"] is not None and verifier in {
                group["holder"],
                group["startup"]["agent_id"],
                self.recovery_owner,
            }:
                raise Refused("independent_verifier_required")
            if not passed:
                self._text(self.recovery_owner, self.ops_issue)
            if group["startup"] is None:
                self._remove_work_lock(conn, lease_id)
            conn.execute(
                "INSERT OR REPLACE INTO broker_verifications VALUES (?,?,?)",
                (lease_id, verifier, evidence),
            )
            conn.execute(
                "UPDATE broker_groups SET state=?, recovery_owner=?, ops_issue=? WHERE lease_id=?",
                (
                    "released" if passed else "quarantine",
                    None if passed else self.recovery_owner,
                    None if passed else self.ops_issue,
                    lease_id,
                ),
            )
            self._event(
                conn,
                "leader_evidence",
                now,
                group,
                verifier=verifier,
                evidence=evidence,
                passed=passed,
            )
            conn.execute("DELETE FROM broker_reconcile WHERE lease_id=?", (lease_id,))
            return self._view(conn, lease_id)

    @staticmethod
    def _remove_work_lock(conn, lease_id):
        """Release cleanup for a physical lease's SDK lock: only the file this lease installed,
        and only once its holder process is gone. A foreign or replaced lock is left alone."""
        row = conn.execute(
            "SELECT lock_path,owner,peer FROM broker_avd_work WHERE lease_id=?", (lease_id,)
        ).fetchone()
        if row is None:
            return
        path, owner, peer = Path(row[0]), json.loads(row[1]), json.loads(row[2])
        try:
            observed = process_identity(owner["pid"])
            alive = all(observed[k] == peer[k] for k in observed if k in peer)
        except (OSError, ValueError, IndexError):
            alive = False
        if alive:
            raise Refused("execution_lock_busy")
        try:
            if json.loads(path.read_text()) == owner:
                path.unlink()
        except (FileNotFoundError, ValueError):
            pass  # already gone, or not a lock this lease installed
        except OSError as exc:
            # The owned lock may remain: do not let release complete over it.
            raise Refused("execution_lock_cleanup_failed") from exc

    def revoke(self, lease_id, *, actor, role):
        """Trusted control-plane entry point. The caller authenticates role; no holder RPC."""
        self._text(actor)
        if role not in {"cheese", "ops"}:
            raise Refused("revoke_forbidden")
        with self.transaction() as (conn, now):
            group = self._view(conn, lease_id)
            if group["state"] == "active":
                self._event(conn, "revoke", now, group, actor=actor)
                conn.execute(
                    "UPDATE broker_groups SET state='fencing' WHERE lease_id=?", (lease_id,)
                )
            return self._view(conn, lease_id)

    def recover_quarantine(self, lease_id, *, recovery_owner, evidence):
        """Named owner supplies recovery evidence; leader verification still follows."""
        self._text(recovery_owner, evidence)
        with self.transaction() as (conn, now):
            if self._maintenance_active(conn):
                raise Refused("maintenance")
            group = self._view(conn, lease_id)
            if group["state"] != "quarantine" or group["recovery_owner"] != recovery_owner:
                raise Refused("recovery_owner_required")
            self._event(conn, "recovery_evidence", now, group, evidence=evidence)
            conn.execute("UPDATE broker_groups SET state='verifying' WHERE lease_id=?", (lease_id,))
            return self._view(conn, lease_id)

    @staticmethod
    def _maintenance_state(conn):
        row = conn.execute(
            "SELECT active, updated_at, reason FROM broker_maintenance WHERE singleton=1"
        ).fetchone()
        if row is None:
            return {"active": False, "updated_at": None, "reason": None}
        return {
            "active": bool(row["active"]),
            "updated_at": row["updated_at"],
            "reason": row["reason"],
        }

    @staticmethod
    def _maintenance_active(conn):
        row = conn.execute("SELECT active FROM broker_maintenance WHERE singleton=1").fetchone()
        return bool(row and row[0])

    @staticmethod
    def _in_flight_groups(conn):
        return [
            r[0]
            for r in conn.execute(
                "SELECT lease_id FROM broker_groups "
                "WHERE state IN ('active', 'fencing', 'cleaning', 'verifying') "
                "ORDER BY lease_id"
            ).fetchall()
        ]

    def maintenance(self, *, action, timeout=300, reason=None, owner=None):
        """Leader control plane: begin, end, or read the persisted maintenance barrier."""
        if action not in {"begin", "end", "status"}:
            raise Refused("invalid_request")
        if reason is not None:
            self._text(reason)
        if owner is not None:
            self._text(owner)
        if action == "status":
            with self.transaction(allow_audit_failure=True) as (conn, now):
                return self._maintenance_state(conn)
        if action == "end":
            with self.transaction(allow_audit_failure=True) as (conn, now):
                current = conn.execute(
                    "SELECT active, owner FROM broker_maintenance WHERE singleton=1"
                ).fetchone()
                if current is not None and current["active"]:
                    if owner is None or owner != current["owner"]:
                        raise Refused("maintenance_not_yours")
                    conn.execute(
                        "UPDATE broker_maintenance SET active=0, updated_at=?, reason=NULL, "
                        "owner=NULL WHERE singleton=1",
                        (now,),
                    )
                    audit.enqueue(
                        conn,
                        "maintenance_end",
                        now,
                        agent="control",
                        run_id="control",
                        issue="maintenance",
                        devices=[],
                    )
                    self._schedule(conn, now)
                return self._maintenance_state(conn)
        if (
            isinstance(timeout, bool)
            or type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise Refused("invalid_request")
        self._text(owner)

        deadline = self.monotonic() + timeout
        acquired_owner = False
        settled = False
        try:
            while True:
                with self.transaction(allow_audit_failure=True) as (conn, now):
                    self._expire(conn, now)
                    current = conn.execute(
                        "SELECT active, owner FROM broker_maintenance WHERE singleton=1"
                    ).fetchone()
                    if not acquired_owner:
                        if current is not None and current["active"]:
                            if timeout == 0 or self._mono >= deadline:
                                settled = True
                                raise Refused("maintenance_timeout")
                        else:
                            conn.execute(
                                "INSERT INTO broker_maintenance VALUES (1,1,?,?,?) "
                                "ON CONFLICT(singleton) DO UPDATE SET active=1, "
                                "updated_at=excluded.updated_at, reason=excluded.reason, "
                                "owner=excluded.owner",
                                (now, reason, owner),
                            )
                            acquired_owner = True
                    elif current is None or not current["active"] or current["owner"] != owner:
                        settled = True
                        raise Refused("maintenance_interrupted")

                    if acquired_owner:
                        busy = self._in_flight_groups(conn)
                        if not busy:
                            audit.enqueue(
                                conn,
                                "maintenance_begin",
                                now,
                                agent="control",
                                run_id="control",
                                issue="maintenance",
                                devices=[],
                                reason=reason,
                            )
                            settled = True
                            return dict(self._maintenance_state(conn), owner=owner)
                        if timeout == 0 or self._mono >= deadline:
                            conn.execute(
                                "UPDATE broker_maintenance SET active=0, updated_at=?, "
                                "reason=NULL, owner=NULL WHERE singleton=1 AND owner=?",
                                (now, owner),
                            )
                            audit.enqueue(
                                conn,
                                "maintenance_timeout",
                                now,
                                agent="control",
                                run_id="control",
                                issue="maintenance",
                                devices=[],
                                in_flight=busy,
                            )
                            settled = True
                            raise Refused("maintenance_timeout", in_flight=busy)
                remaining = deadline - self._mono
                if remaining > 0:
                    time.sleep(min(0.05, remaining))
        finally:
            if acquired_owner and not settled:
                try:
                    with self.transaction(allow_audit_failure=True) as (conn, now):
                        conn.execute(
                            "UPDATE broker_maintenance SET active=0, updated_at=?, "
                            "reason=NULL, owner=NULL WHERE singleton=1 AND owner=?",
                            (now, owner),
                        )
                except (OSError, sqlite3.Error, Refused):
                    pass

    @staticmethod
    def _text(*values):
        if any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in values):
            raise Refused("invalid_request")

    @staticmethod
    def _ttl(ttl, maximum=3600):
        if type(ttl) is not int or not 300 <= ttl <= maximum:
            raise Refused("invalid_request")

    def _canonical(self, alias):
        device = self.registry.resolve(alias)
        return device.device_id if device else None

    def _expire(self, conn, now):
        # Expiry never frees ownership. Recovery must prove release first.
        for row in conn.execute(
            "SELECT lease_id FROM broker_groups WHERE state='active' AND expires_at <= ?", (now,)
        ).fetchall():
            self._event(conn, "expire", now, self._view(conn, row[0]))
        conn.execute(
            "UPDATE broker_groups SET state='fencing' WHERE state='active' AND expires_at <= ?",
            (now,),
        )
        self._schedule(conn, now)

    def _candidates(self, pool, target=None, *, starting=False, model=None, api=None):
        if starting:
            proof = self._admission.startup
            device = (
                self.registry.resolve(target)
                if target
                else next((d for d in self.registry.devices() if d.kind == "avd"), None)
            )
            return (
                [device.device_id]
                if (
                    pool == "avd"
                    and device is not None
                    and device.kind == "avd"
                    and not device.restricted
                    and proof is not None
                    and json.loads(json.dumps(asdict(device))) == proof.get("device")
                )
                else []
            )
        ids = canonical_ids([target] if target else self.admitted, self._canonical)
        return [
            canonical
            for canonical in ids
            if self.registry.resolve(canonical).pool == pool
            and self.registry.resolve(canonical).pool != "spare"
            and (model is None or self.registry.resolve(canonical).model == model)
            and (api is None or self.registry.resolve(canonical).api == api)
            and self.admitted.get(canonical)
            and self._canonical(self.admitted[canonical]) == canonical
            and self.registry.eligible(self.admitted[canonical], "device")
        ]

    @staticmethod
    def _used(conn, now, devices):
        conn.executemany(
            "INSERT INTO broker_device_usage VALUES (?,?) ON CONFLICT(device_id) "
            "DO UPDATE SET last_used_at=excluded.last_used_at",
            [(device, now) for device in devices],
        )

    @staticmethod
    def _usage(conn):
        # Historical groups provide a fallback on the first upgraded decision.
        used = dict(
            conn.execute(
                "SELECT d.device_id, max(g.started_at) FROM broker_devices d "
                "JOIN broker_groups g USING (lease_id) GROUP BY d.device_id"
            )
        )
        used.update(conn.execute("SELECT device_id,last_used_at FROM broker_device_usage"))
        return used

    def _idle_order(self, conn, devices):
        used = self._usage(conn)
        return sorted(devices, key=lambda device: (used.get(device, float("-inf")), device))

    @staticmethod
    def _tickets(conn):
        return conn.execute(
            "SELECT * FROM broker_tickets WHERE state IN ('queued','offered') "
            "ORDER BY position, ticket_id"
        ).fetchall()

    @staticmethod
    def _occupied(conn):
        return {
            r["device_id"]: r["lease_id"]
            for r in conn.execute(
                "SELECT d.device_id, d.lease_id FROM broker_devices d JOIN broker_groups g "
                "ON d.lease_id=g.lease_id WHERE g.state != 'released'"
            )
        }

    @staticmethod
    def _ticket_view(conn, ticket_id):
        row = conn.execute(
            "SELECT * FROM broker_tickets WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
        if row is None:
            raise Refused("ticket_unknown")
        result = dict(row)
        result["reserved"] = json.loads(result["reserved"])
        wait = conn.execute(
            "SELECT * FROM broker_ticket_wait WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
        result["binding"] = json.loads(wait["binding"]) if wait and wait["binding"] else None
        result["last_activity"] = wait["last_activity"] if wait else None
        filters = conn.execute(
            "SELECT model,api FROM broker_ticket_filters WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
        result.update(dict(filters) if filters else {"model": None, "api": None})
        return result

    def _ticket_owned(self, conn, ticket_id, principal, agent_id, issue_id):
        ticket = self._ticket_view(conn, ticket_id)
        if (ticket["principal"], ticket["agent_id"], ticket["issue_id"]) != (
            principal,
            agent_id,
            issue_id,
        ):
            raise Refused("ticket_not_yours")
        return ticket

    def ticket_status(self, *, ticket_id, principal, agent_id, issue_id):
        self._text(ticket_id, principal, agent_id, issue_id)
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            self._ticket_owned(conn, ticket_id, principal, agent_id, issue_id)
            conn.execute(
                "UPDATE broker_ticket_wait SET last_activity=? WHERE ticket_id=? "
                "AND EXISTS (SELECT 1 FROM broker_tickets WHERE ticket_id=? AND state IN ('queued','offered'))",
                (now, ticket_id, ticket_id),
            )
            return self._ticket_view(conn, ticket_id)

    @staticmethod
    def _park_binding(conn, ticket_id, run_id):
        conn.execute("INSERT OR IGNORE INTO broker_parked_runs VALUES (?,?)", (ticket_id, run_id))
        conn.execute("UPDATE broker_ticket_wait SET binding=NULL WHERE ticket_id=?", (ticket_id,))

    def park(self, *, ticket_id, principal, agent_id, issue_id, run_id):
        self._text(ticket_id, principal, agent_id, issue_id, run_id)
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            ticket = self._ticket_owned(conn, ticket_id, principal, agent_id, issue_id)
            if ticket["state"] not in {"queued", "offered"}:
                raise Refused("ticket_closed")
            if ticket["binding"] and ticket["binding"]["run_id"] != run_id:
                raise Refused("run_not_yours")
            self._park_binding(conn, ticket_id, run_id)
            return self._ticket_view(conn, ticket_id)

    def claim(self, *, ticket_id, principal, agent_id, issue_id, run_id, binding, idempotency_key):
        return self._claim(
            ticket_id=ticket_id,
            principal=principal,
            agent_id=agent_id,
            issue_id=issue_id,
            run_id=run_id,
            binding=binding,
            idempotency_key=idempotency_key,
        )

    def claim_startup(
        self, *, ticket_id, principal, agent_id, issue_id, run_id, binding, idempotency_key
    ):
        with self.admission_guard():
            return self._claim(
                ticket_id=ticket_id,
                principal=principal,
                agent_id=agent_id,
                issue_id=issue_id,
                run_id=run_id,
                binding=binding,
                idempotency_key=idempotency_key,
                starting=True,
            )

    @staticmethod
    def _starting_ticket(conn, ticket):
        return (
            conn.execute(
                "SELECT 1 FROM broker_startup_tickets WHERE ticket_id=?", (ticket["ticket_id"],)
            ).fetchone()
            is not None
        )

    def _ticket_candidates(self, conn, ticket, startup_claim=None):
        if self._starting_ticket(conn, ticket):
            proof = self._admission.startup
            binding = self._ticket_view(conn, ticket["ticket_id"])["binding"]
            run_id = (
                binding["run_id"]
                if binding
                else (
                    startup_claim[1]
                    if startup_claim and startup_claim[0] == ticket["ticket_id"]
                    else None
                )
            )
            if (
                not run_id
                or not proof
                or any(
                    proof.get(k) != value
                    for k, value in (
                        ("principal", ticket["principal"]),
                        ("agent_id", ticket["agent_id"]),
                        ("issue_id", ticket["issue_id"]),
                        ("run_id", run_id),
                    )
                )
            ):
                return []
        filters = conn.execute(
            "SELECT model,api FROM broker_ticket_filters WHERE ticket_id=?", (ticket["ticket_id"],)
        ).fetchone()
        return self._candidates(
            ticket["pool"],
            ticket["device_id"],
            starting=self._starting_ticket(conn, ticket),
            **(dict(filters) if filters else {}),
        )

    def _claim(
        self,
        *,
        ticket_id,
        principal,
        agent_id,
        issue_id,
        run_id,
        binding,
        idempotency_key,
        starting=False,
    ):
        self._text(ticket_id, principal, agent_id, issue_id, run_id, idempotency_key)
        if not isinstance(binding, dict):
            raise Refused("invalid_request")
        binding = self._binding(binding, run_id, principal, agent_id, issue_id)
        fingerprint = json.dumps(
            ["claim-startup" if starting else "claim", ticket_id, agent_id, issue_id, binding],
            sort_keys=True,
        )
        snapshot_state = {
            "snapshots": {},
            "sample_starts": {},
            "sample_ends": {},
            "failed": set(),
        }

        def prepare_snapshots(conn):
            if self.snapshot_io is None or starting or binding["mode"] not in {"local", "managed"}:
                return
            try:
                self._require_authority_if_present(conn)
                if self._replay(conn, principal, run_id, idempotency_key, fingerprint) is not None:
                    return
                ticket = self._ticket_owned(conn, ticket_id, principal, agent_id, issue_id)
            except Refused:
                return
            if (
                self.draining
                or self._maintenance_active(conn)
                or self._admission.unavailable
                or not self._admission.audit_ok
                or conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone()
            ):
                return
            if (
                ticket["pool"] != "rig"
                or ticket["state"] != "offered"
                or ticket["binding"] is not None
            ):
                return
            if conn.execute(
                "SELECT 1 FROM broker_parked_runs WHERE ticket_id=? AND run_id=?",
                (ticket_id, run_id),
            ).fetchone():
                return
            if conn.execute(
                "SELECT 1 FROM broker_groups WHERE principal=? AND run_id=? AND state != 'released'",
                (principal, run_id),
            ).fetchone():
                return
            for dev_id in ticket["reserved"]:
                dev = self.registry.resolve(dev_id)
                if not is_device_autoclean_scoped(
                    dev, pool=ticket["pool"], binding=binding, starting=False
                ):
                    continue
                endpoint = self.admitted.get(dev_id)
                if not endpoint:
                    snapshot_state["failed"].add(dev_id)
                    continue
                try:
                    sample_start = self.clock()
                    snap = self.snapshot_io(dev_id, endpoint)
                    sample_end = self.clock()
                    validate_snapshot(snap)
                except _SNAPSHOT_ERRORS:
                    snapshot_state["failed"].add(dev_id)
                else:
                    snapshot_state["snapshots"][dev_id] = snap
                    snapshot_state["sample_starts"][dev_id] = sample_start
                    snapshot_state["sample_ends"][dev_id] = sample_end

        with self.transaction(prepare=prepare_snapshots) as (conn, now):
            self._require_authority(conn)
            self._expire(conn, now)
            replay = self._replay(conn, principal, run_id, idempotency_key, fingerprint)
            if replay is not None:
                if starting:
                    return self._startup_replay(conn, replay)
                return replay
            ticket = self._ticket_owned(conn, ticket_id, principal, agent_id, issue_id)
            if starting != self._starting_ticket(conn, ticket):
                raise Refused("access_phase_denied")
            if starting:
                proof = self._startup_proof(
                    conn, now, principal, agent_id, issue_id, run_id, binding, ticket["device_id"]
                )
                transfer = self._claim_transfer(conn, now, ticket["device_id"], proof)
            else:
                transfer = None
            if conn.execute(
                "SELECT 1 FROM broker_parked_runs WHERE ticket_id=? AND run_id=?",
                (ticket_id, run_id),
            ).fetchone():
                raise Refused("run_parked")
            if starting and ticket["binding"] is None and transfer is None:
                # A new managed run has now passed the trusted proof check. Offer
                # and claim atomically; an unrelated proof cannot reserve FIFO space.
                self._schedule(conn, now, startup_claim=(ticket_id, run_id))
                ticket = self._ticket_view(conn, ticket_id)
            if self.draining:
                raise Refused("draining")
            if self._maintenance_active(conn):
                raise Refused("maintenance")
            if conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone():
                raise Refused("restart_reconcile")
            if ticket["binding"] is not None:
                raise Refused("ticket_not_parked")
            devices = ticket["reserved"]
            if transfer is not None:
                target = ticket["device_id"]
                if target in self._occupied(conn):
                    raise Refused("device_busy")
                for other in self._tickets(conn):
                    if other["ticket_id"] == ticket_id:
                        break
                    if target in self._ticket_candidates(conn, other):
                        raise Refused("device_busy")
                if any(
                    target in json.loads(other["reserved"])
                    for other in self._tickets(conn)
                    if other["ticket_id"] != ticket_id and other["state"] == "offered"
                ):
                    raise Refused("device_busy")
                devices = [target]
            elif ticket["state"] != "offered":
                raise Refused("ticket_not_offered")
            if (
                self.snapshot_io is not None
                and not starting
                and transfer is None
                and any(
                    is_device_autoclean_scoped(
                        self.registry.resolve(dev_id),
                        pool=ticket["pool"],
                        binding=binding,
                        starting=False,
                    )
                    and (
                        dev_id in snapshot_state["failed"]
                        or dev_id not in snapshot_state["snapshots"]
                    )
                    for dev_id in devices
                )
            ):
                conn.execute(
                    "UPDATE broker_tickets SET state='queued', reserved='[]', offer_expires_at=NULL "
                    "WHERE ticket_id=?",
                    (ticket_id,),
                )
                conn.execute("DELETE FROM broker_offer_clock WHERE ticket_id=?", (ticket_id,))
                self._schedule(conn, now, excluded=snapshot_state["failed"])
                raise Refused("device_busy", ticket=self._ticket_view(conn, ticket_id), holder=None)
            purpose = conn.execute(
                "SELECT purpose FROM broker_ticket_wait WHERE ticket_id=?", (ticket_id,)
            ).fetchone()[0]
            response = self._grant(
                conn,
                now,
                principal,
                run_id,
                purpose,
                ticket["pool"],
                ticket["ttl"],
                devices,
                binding,
                agent_id=agent_id,
                issue_id=issue_id,
                starting=starting,
                snapshots=snapshot_state["snapshots"],
                snapshot_sample_bounds=(
                    snapshot_state["sample_starts"],
                    snapshot_state["sample_ends"],
                ),
            )
            conn.execute(
                "UPDATE broker_tickets SET state='claimed', reserved='[]' WHERE ticket_id=?",
                (ticket_id,),
            )
            conn.execute(
                "UPDATE broker_ticket_wait SET last_activity=? WHERE ticket_id=?", (now, ticket_id)
            )
            conn.execute("DELETE FROM broker_offer_clock WHERE ticket_id=?", (ticket_id,))
            if ticket["offer_expires_at"] is not None:
                readback = ticket["offer_expires_at"] - 900
                conn.execute(
                    "INSERT INTO broker_claim_latency VALUES (?,?,?,?,?,?)",
                    (
                        ticket_id,
                        ticket["offer_sequence"],
                        readback,
                        now,
                        max(0, now - readback),
                        run_id,
                    ),
                )
            self._record(conn, principal, run_id, idempotency_key, fingerprint, response)
            self._schedule(conn, now)
        self.boundary("startup:committed" if starting else "claim:committed")
        return response

    def pending_offers(self):
        """Owner-only snapshot; no poll refresh and no client property credential."""
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            if self._maintenance_active(conn):
                return []
            return [
                dict(t)
                for t in self._tickets(conn)
                if t["state"] == "offered" and t["offer_expires_at"] is None
            ]

    def cancel_ticket(self, *, ticket_id, principal, agent_id, issue_id):
        self._text(ticket_id, principal, agent_id, issue_id)
        with self.transaction() as (conn, now):
            self._ticket_owned(conn, ticket_id, principal, agent_id, issue_id)
            conn.execute(
                "UPDATE broker_tickets SET state='cancelled', reserved='[]', "
                "offer_expires_at=NULL WHERE ticket_id=? AND state IN ('queued','offered')",
                (ticket_id,),
            )
            conn.execute("DELETE FROM broker_offer_clock WHERE ticket_id=?", (ticket_id,))
            self._expire(conn, now)
            return self._ticket_view(conn, ticket_id)

    def start_offer_window(self, ticket_id, offer_sequence):
        """Trusted signal worker calls this only after matching property read-back."""
        self._text(ticket_id)
        if type(offer_sequence) is not int or offer_sequence < 1:
            raise Refused("invalid_request")
        with self.transaction() as (conn, now):
            self._expire(conn, now)
            if self._maintenance_active(conn):
                raise Refused("maintenance")
            ticket = self._ticket_view(conn, ticket_id)
            if ticket["state"] != "offered" or ticket["offer_sequence"] != offer_sequence:
                raise Refused("offer_stale")
            if ticket["offer_expires_at"] is None:
                conn.execute(
                    "INSERT OR REPLACE INTO broker_offer_clock VALUES (?,?)",
                    (ticket_id, self._mono + 900),
                )
            conn.execute(
                "UPDATE broker_tickets SET offer_expires_at=? "
                "WHERE ticket_id=? AND offer_expires_at IS NULL",
                (now + 900, ticket_id),
            )
            return self._ticket_view(conn, ticket_id)

    def _schedule(self, conn, now, startup_claim=None, excluded=()):
        conn.execute(
            "UPDATE broker_tickets SET state='cancelled', reserved='[]', offer_expires_at=NULL "
            "WHERE state IN ('queued','offered') AND ticket_id IN "
            "(SELECT ticket_id FROM broker_ticket_wait WHERE last_activity <= ?)",
            (now - 4500,),
        )
        conn.execute(
            "DELETE FROM broker_offer_clock WHERE ticket_id IN "
            "(SELECT ticket_id FROM broker_tickets WHERE state='cancelled')"
        )
        if (
            self._authority(conn)["state"] != "enabled"
            or self.draining
            or self._maintenance_active(conn)
            or conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone()
        ):
            return
        for ticket in self._tickets(conn):
            deadline = conn.execute(
                "SELECT expires_mono FROM broker_offer_clock WHERE ticket_id=?",
                (ticket["ticket_id"],),
            ).fetchone()
            if ticket["offer_expires_at"] is not None and (
                ticket["offer_expires_at"] <= now or (deadline and self._mono >= deadline[0])
            ):
                tail = conn.execute(
                    "SELECT coalesce(max(position),0)+1 FROM broker_tickets"
                ).fetchone()[0]
                conn.execute(
                    "UPDATE broker_tickets SET missed_offers=missed_offers+1, "
                    "state=CASE WHEN missed_offers+1 >= 2 THEN 'cancelled' ELSE 'queued' END, "
                    "position=?, reserved='[]', offer_expires_at=NULL WHERE ticket_id=?",
                    (tail, ticket["ticket_id"]),
                )
                conn.execute(
                    "DELETE FROM broker_offer_clock WHERE ticket_id=?", (ticket["ticket_id"],)
                )
        occupied = self._occupied(conn)
        excluded_set = set(excluded)
        blocked = set()
        # ponytail: linear queue scan; index conflict sets if measured queue size requires it.
        for ticket in self._tickets(conn):
            candidates = self._ticket_candidates(conn, ticket, startup_claim)
            conflict = bool(blocked.intersection(candidates))
            blocked.update(candidates)
            free = (
                self._idle_order(
                    conn,
                    [
                        d
                        for d in candidates
                        if d not in occupied
                        and d not in self._admission.blocked
                        and d not in excluded_set
                    ],
                )
                if not conflict
                else []
            )
            previous = json.loads(ticket["reserved"])
            reserved = (
                previous
                if ticket["state"] == "offered" and set(previous) <= set(free)
                else free[: ticket["count"]]
            )
            offered = len(reserved) == ticket["count"]
            state = "offered" if offered else "queued"
            new_offer = offered and (ticket["state"] != "offered" or previous != reserved)
            sequence = ticket["offer_sequence"] + new_offer
            if new_offer or not offered:
                conn.execute(
                    "DELETE FROM broker_offer_clock WHERE ticket_id=?", (ticket["ticket_id"],)
                )
            conn.execute(
                "UPDATE broker_tickets SET state=?, reserved=?, offer_sequence=?, "
                "offer_expires_at=CASE WHEN ? THEN offer_expires_at ELSE NULL END WHERE ticket_id=?",
                (
                    state,
                    json.dumps(reserved),
                    sequence,
                    offered and not new_offer,
                    ticket["ticket_id"],
                ),
            )

    @staticmethod
    def _view(conn, lease_id):
        row = conn.execute("SELECT * FROM broker_groups WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None:
            raise Refused("lease_unknown")
        group = dict(row)
        group["holder"] = group.pop("principal")
        devices = conn.execute(
            "SELECT device_id, endpoint, restricted, space_epoch "
            "FROM broker_devices WHERE lease_id=? ORDER BY device_id",
            (lease_id,),
        ).fetchall()
        group["devices"] = [dict(d, restricted=bool(d["restricted"])) for d in devices]
        binding = conn.execute(
            "SELECT binding FROM broker_bindings WHERE lease_id=?", (lease_id,)
        ).fetchone()
        group["binding"] = json.loads(binding[0]) if binding else None
        access = conn.execute(
            "SELECT phase,startup FROM broker_access WHERE lease_id=?", (lease_id,)
        ).fetchone()
        group["access_phase"] = access[0] if access else "work"
        group["startup"] = json.loads(access[1]) if access and access[1] else None
        group["grants"] = [
            dict(row)
            for row in conn.execute(
                "SELECT device_id,agent_id,issue_id,run_id,reference,granted_at,expires_at "
                "FROM broker_claim_grants WHERE lease_id=? ORDER BY device_id",
                (lease_id,),
            )
        ]
        if group["state"] == "quarantine":
            check_row = conn.execute(
                "SELECT check_name FROM broker_fence_steps "
                "WHERE lease_id=? AND check_name IS NOT NULL ORDER BY seq DESC LIMIT 1",
                (lease_id,),
            ).fetchone()
            if check_row is not None:
                group["check_name"] = check_row[0]
        return group

    @staticmethod
    def _replay(conn, principal, run_id, key, fingerprint):
        row = conn.execute(
            "SELECT fingerprint, response FROM broker_requests "
            "WHERE principal=? AND run_id=? AND key=?",
            (principal, run_id, key),
        ).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise Refused("idempotency_conflict")
        return json.loads(row["response"])

    @staticmethod
    def _record(conn, principal, run_id, key, fingerprint, response):
        conn.execute(
            "INSERT INTO broker_requests VALUES (?,?,?,?,?)",
            (principal, run_id, key, fingerprint, json.dumps(response)),
        )

    def _startup_replay(self, conn, replay):
        group = self._view(conn, replay["lease_id"])
        if group["state"] != "active":
            raise Refused("lease_not_active")
        if self._admission.unavailable or not self._admission.audit_ok:
            raise Refused("admission_unavailable")
        return group

    def acquire(
        self,
        *,
        principal,
        run_id,
        purpose,
        pool="rig",
        device_id=None,
        model=None,
        api=None,
        count=1,
        ttl=1800,
        idempotency_key,
        agent_id=None,
        issue_id=None,
        binding=None,
    ):
        return self._acquire(
            principal=principal,
            run_id=run_id,
            purpose=purpose,
            pool=pool,
            device_id=device_id,
            model=model,
            api=api,
            count=count,
            ttl=ttl,
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            issue_id=issue_id,
            binding=binding,
        )

    def start(
        self,
        *,
        principal,
        agent_id,
        issue_id,
        run_id,
        purpose,
        device_id,
        binding,
        idempotency_key,
        ttl=1800,
        count=1,
    ):
        """Owner control only. Commit admission; no process or device operation here."""
        with self.admission_guard():
            return self._acquire(
                principal=principal,
                run_id=run_id,
                purpose=purpose,
                pool="avd",
                device_id=device_id,
                count=count,
                ttl=ttl,
                idempotency_key=idempotency_key,
                agent_id=agent_id,
                issue_id=issue_id,
                binding=binding,
                starting=True,
            )

    _CONSENT = frozenset(
        {
            "claim_id",
            "owner",
            "run_id",
            "census_generation",
            "reference",
            "device_id",
            "serial",
            "agent_id",
            "issue_id",
            "grant_reference",
        }
    )

    def transfer_physical(
        self,
        *,
        principal,
        agent_id,
        issue_id,
        run_id,
        device_id,
        binding,
        consent,
        actor,
        actor_run_id,
        idempotency_key,
        ttl=1800,
    ):
        """Owner control only. Move one exact Android claim on a physical device into a lease.

        The claim owner's consent names the claim, device, serial, run, issue, live
        admission grant and census generation. Nothing else can transfer a claim, and
        a refusal leaves the claim, the queue and every reservation untouched. `actor`
        is an unverified label of who operates this call, distinct from the claim owner.
        """
        request_args = dict(locals())
        snapshot_state = {
            "snapshots": {},
            "sample_starts": {},
            "sample_ends": {},
            "failed": set(),
        }
        with self.admission_guard():
            target_early = self._canonical(device_id)

            def prepare_transfer(conn):
                if self.snapshot_io is None or not target_early:
                    return
                device = self.registry.resolve(target_early)
                if not is_device_autoclean_scoped(
                    device, pool=device.pool if device else None, binding=binding, starting=False
                ):
                    return
                try:
                    self._require_authority_if_present(conn)
                    self._text(principal, agent_id, issue_id, run_id, device_id, idempotency_key)
                    self._text(actor, actor_run_id)
                    self._ttl(ttl)
                    if not isinstance(consent, dict) or set(consent) != self._CONSENT:
                        return
                    if not isinstance(binding, dict) or binding.get("mode") != "managed":
                        return
                    bound = self._binding(binding, run_id, principal, agent_id, issue_id)
                    fp = json.dumps(
                        [
                            "transfer-physical",
                            target_early,
                            ttl,
                            agent_id,
                            issue_id,
                            bound,
                            consent,
                        ],
                        sort_keys=True,
                    )
                    if self._replay(conn, principal, run_id, idempotency_key, fp) is not None:
                        return
                except Refused:
                    return
                if (
                    self.draining
                    or self._maintenance_active(conn)
                    or self._admission.unavailable
                    or not self._admission.audit_ok
                    or conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone()
                    or target_early in self._occupied(conn)
                    or any(
                        target_early in self._ticket_candidates(conn, t)
                        or target_early in json.loads(t["reserved"])
                        for t in self._tickets(conn)
                    )
                ):
                    return
                endpoint = self.admitted.get(target_early)
                if not endpoint:
                    snapshot_state["failed"].add(target_early)
                    return
                try:
                    sample_start = self.clock()
                    snap = self.snapshot_io(target_early, endpoint)
                    sample_end = self.clock()
                    validate_snapshot(snap)
                except _SNAPSHOT_ERRORS:
                    snapshot_state["failed"].add(target_early)
                else:
                    snapshot_state["snapshots"][target_early] = snap
                    snapshot_state["sample_starts"][target_early] = sample_start
                    snapshot_state["sample_ends"][target_early] = sample_end

            with self.decision("transfer_physical", request_args, prepare=prepare_transfer) as (
                conn,
                now,
                entry,
            ):
                self._require_authority_if_present(conn)
                self._text(principal, agent_id, issue_id, run_id, device_id, idempotency_key)
                self._text(actor, actor_run_id)
                self._ttl(ttl)
                if not isinstance(consent, dict) or set(consent) != self._CONSENT:
                    raise Refused("invalid_request")
                if not isinstance(binding, dict) or binding.get("mode") != "managed":
                    raise Refused("run_not_live")
                binding = self._binding(binding, run_id, principal, agent_id, issue_id)
                target = self._canonical(device_id)
                fingerprint = json.dumps(
                    ["transfer-physical", target, ttl, agent_id, issue_id, binding, consent],
                    sort_keys=True,
                )
                self._expire(conn, now)
                replay = self._replay(conn, principal, run_id, idempotency_key, fingerprint)
                if replay is not None:
                    return self._decide(entry, self._startup_replay(conn, replay))
                if self.draining:
                    raise Refused("draining")
                if self._maintenance_active(conn):
                    raise Refused("maintenance")
                if self._admission.unavailable or not self._admission.audit_ok:
                    raise Refused("admission_unavailable")
                if conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone():
                    raise Refused("restart_reconcile")
                device = self.registry.resolve(target) if target else None
                grant = self._admission.grants.get(target)
                if (
                    device is None
                    or device.kind != "physical"
                    or device.restricted
                    or not device.identity_confirmed
                    or target not in self._candidates(device.pool, target)
                    or grant is None
                    or not now < grant["expires_at"]
                    or (
                        consent["device_id"],
                        consent["serial"],
                        consent["agent_id"],
                        consent["issue_id"],
                        consent["grant_reference"],
                    )
                    != (target, self.admitted[target], agent_id, issue_id, grant["reference"])
                ):
                    raise Refused("claim_handoff_denied")
                claim = self._claim_transfer(
                    conn,
                    now,
                    target,
                    {"claim_handoff": consent, "principal": principal, "run_id": run_id},
                )
                if claim["reference"] != consent["reference"]:
                    raise Refused("claim_handoff_denied")
                # FIFO and reservations stand: never jump a queued or offered ticket.
                if target in self._occupied(conn) or any(
                    target in self._ticket_candidates(conn, ticket)
                    or target in json.loads(ticket["reserved"])
                    for ticket in self._tickets(conn)
                ):
                    raise Refused("device_busy")
                if (
                    self.snapshot_io is not None
                    and is_device_autoclean_scoped(
                        device, pool=device.pool, binding=binding, starting=False
                    )
                    and target not in snapshot_state["snapshots"]
                ):
                    raise Refused("snapshot_unavailable")
                response = self._grant(
                    conn,
                    now,
                    principal,
                    run_id,
                    issue_id,
                    device.pool,
                    ttl,
                    [target],
                    binding,
                    agent_id=agent_id,
                    issue_id=issue_id,
                    physical=(claim, consent, actor, actor_run_id),
                    snapshots=snapshot_state["snapshots"],
                    snapshot_sample_bounds=(
                        snapshot_state["sample_starts"],
                        snapshot_state["sample_ends"],
                    ),
                )
                self._record(conn, principal, run_id, idempotency_key, fingerprint, response)
                self._decide(entry, response)
        self.boundary("transfer-physical:committed")
        return response

    def launch_startup(self, *, lease_id, principal, run_id):
        """Owner control only; a visible grant reference is never launch authority."""
        from startup import launch

        return launch(self, lease_id=lease_id, principal=principal, run_id=run_id)

    def verify_startup(self, *, lease_id, principal, run_id):
        """Recheck actual process/guest binding. This never grants work access."""
        from startup import verify

        return verify(self, lease_id=lease_id, principal=principal, run_id=run_id)

    def _startup_proof(self, conn, now, principal, agent_id, issue_id, run_id, binding, target):
        proof = self._admission.startup
        if binding["mode"] != "managed":
            raise Refused("run_not_live")
        if (
            not isinstance(proof, dict)
            or proof.get("generation") != self._authority(conn)["generation"]
            or any(
                proof.get(k) != v
                for k, v in (
                    ("principal", principal),
                    ("agent_id", agent_id),
                    ("issue_id", issue_id),
                    ("run_id", run_id),
                )
            )
            or target not in self._candidates("avd", target, starting=True)
            or not now < proof["grant"]["expires_at"]
        ):
            raise Refused("startup_not_admitted")
        return proof

    def _claim_transfer(self, conn, now, target, proof):
        if "claim_handoff" not in proof:
            return None
        from device_lease.claims import authorized_handoff

        if (
            self._admission.unavailable
            or target in self._admission.artemis
            or not hasattr(self.admission_guard, "path")
        ):
            raise Refused("admission_unavailable")
        try:
            return authorized_handoff(conn, self.admission_guard.path, target, proof, now)
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise Refused("claim_handoff_denied") from exc

    def _acquire(
        self,
        *,
        principal,
        run_id,
        purpose,
        pool="rig",
        device_id=None,
        model=None,
        api=None,
        count=1,
        ttl=1800,
        idempotency_key,
        agent_id=None,
        issue_id=None,
        binding=None,
        starting=False,
    ):
        agent_id = principal if agent_id is None else agent_id
        issue_id = purpose if issue_id is None else issue_id
        binding = self._binding(binding, run_id, principal, agent_id, issue_id)
        request_args = dict(locals())
        snapshot_state = {
            "snapshots": {},
            "sample_starts": {},
            "sample_ends": {},
            "failed": set(),
        }

        def prepare_snapshots(conn):
            if (
                self.snapshot_io is None
                or starting
                or pool != "rig"
                or binding["mode"] not in {"local", "managed"}
            ):
                return
            try:
                self._require_authority_if_present(conn)
                self._text(principal, run_id, purpose, pool, idempotency_key)
                self._text(agent_id, issue_id)
                self._ttl(ttl, 1800 if pool == "root" else 3600)
                if type(count) is not int or count < 1:
                    return
                if device_id is not None:
                    self._text(device_id)
                if model is not None:
                    self._text(model)
                if api is not None and (type(api) is not int or api < 1):
                    return
                target = self._canonical(device_id) if device_id else None
                fp = json.dumps(
                    [
                        "acquire",
                        pool,
                        target or device_id,
                        count,
                        ttl,
                        purpose,
                        agent_id,
                        issue_id,
                        binding,
                    ]
                    + ([model, api] if model is not None or api is not None else []),
                    sort_keys=True,
                )
                if self._replay(conn, principal, run_id, idempotency_key, fp) is not None:
                    return
            except Refused:
                return
            if (
                self.draining
                or self._maintenance_active(conn)
                or self._admission.unavailable
                or not self._admission.audit_ok
                or conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone()
                or conn.execute(
                    "SELECT 1 FROM broker_tickets WHERE issue_id=? AND state IN ('queued','offered')",
                    (issue_id,),
                ).fetchone()
                or conn.execute(
                    "SELECT 1 FROM broker_groups WHERE principal=? AND run_id=? AND state != 'released'",
                    (principal, run_id),
                ).fetchone()
            ):
                return
            candidates = self._candidates(
                pool, target or device_id, starting=starting, model=model, api=api
            )
            if count > len(candidates):
                return
            occupied = self._occupied(conn)
            free = self._idle_order(
                conn,
                [d for d in candidates if d not in occupied and d not in self._admission.blocked],
            )
            conflict = any(
                set(candidates)
                & (set(self._ticket_candidates(conn, t)) | set(json.loads(t["reserved"])))
                for t in self._tickets(conn)
            )
            if len(free) < count or conflict:
                return
            grantable = 0
            for dev_id in free:
                dev = self.registry.resolve(dev_id)
                if not is_device_autoclean_scoped(
                    dev, pool=pool, binding=binding, starting=starting
                ):
                    grantable += 1
                else:
                    endpoint = self.admitted.get(dev_id)
                    if not endpoint:
                        snapshot_state["failed"].add(dev_id)
                        continue
                    try:
                        sample_start = self.clock()
                        snap = self.snapshot_io(dev_id, endpoint)
                        sample_end = self.clock()
                        validate_snapshot(snap)
                    except _SNAPSHOT_ERRORS:
                        snapshot_state["failed"].add(dev_id)
                    else:
                        snapshot_state["snapshots"][dev_id] = snap
                        snapshot_state["sample_starts"][dev_id] = sample_start
                        snapshot_state["sample_ends"][dev_id] = sample_end
                        grantable += 1
                if grantable >= count:
                    break

        with self.decision(
            "start" if starting else "acquire", request_args, prepare=prepare_snapshots
        ) as (
            conn,
            now,
            entry,
        ):
            self._require_authority(conn)
            self._text(principal, run_id, purpose, pool, idempotency_key)
            self._text(agent_id, issue_id)
            self._ttl(ttl, 1800 if pool == "root" else 3600)
            if type(count) is not int or count < 1:
                raise Refused("invalid_request")
            if device_id is not None:
                self._text(device_id)
            if model is not None:
                self._text(model)
            if api is not None and (type(api) is not int or api < 1):
                raise Refused("invalid_request")
            target = self._canonical(device_id) if device_id else None
            fingerprint = json.dumps(
                [
                    "start" if starting else "acquire",
                    pool,
                    target or device_id,
                    count,
                    ttl,
                    purpose,
                    agent_id,
                    issue_id,
                    binding,
                ]
                + ([model, api] if model is not None or api is not None else []),
                sort_keys=True,
            )
            self._expire(conn, now)
            replay = self._replay(conn, principal, run_id, idempotency_key, fingerprint)
            if replay is not None:
                return self._decide(
                    entry, self._startup_replay(conn, replay) if starting else replay
                )
            if self.draining:
                raise Refused("draining")
            if self._maintenance_active(conn):
                raise Refused("maintenance")
            if self._admission.unavailable or not self._admission.audit_ok:
                raise Refused("admission_unavailable")
            if conn.execute("SELECT 1 FROM broker_reconcile LIMIT 1").fetchone():
                raise Refused("restart_reconcile")
            transfer = None
            if starting:
                proof = self._startup_proof(
                    conn, now, principal, agent_id, issue_id, run_id, binding, target
                )
                if count != 1:
                    raise Refused("impossible_batch")
                transfer = self._claim_transfer(conn, now, target, proof)
            existing = conn.execute(
                "SELECT ticket_id FROM broker_tickets WHERE issue_id=? "
                "AND state IN ('queued','offered')",
                (issue_id,),
            ).fetchone()
            if existing:
                ticket = self._ticket_owned(conn, existing[0], principal, agent_id, issue_id)
                occupied = self._occupied(conn)
                holders = [
                    self._view(conn, occupied[d])
                    for d in self._ticket_candidates(conn, ticket)
                    if d in occupied
                ]
                raise Refused(
                    "device_busy",
                    ticket=ticket,
                    holder=min(holders, key=lambda g: g["expires_at"]) if holders else None,
                )
            candidates = self._candidates(
                pool, target or device_id, starting=starting, model=model, api=api
            )
            if count > len(candidates):
                raise Refused("impossible_batch")
            self._run_budget(conn, now, principal, run_id, pool)
            occupied = self._occupied(conn)
            free = self._idle_order(
                conn,
                [
                    d
                    for d in candidates
                    if d not in occupied
                    and (d not in self._admission.blocked or transfer is not None)
                    and d not in snapshot_state["failed"]
                    and (
                        self.snapshot_io is None
                        or not is_device_autoclean_scoped(
                            self.registry.resolve(d), pool=pool, binding=binding, starting=starting
                        )
                        or d in snapshot_state["snapshots"]
                    )
                ],
            )
            conflict = any(
                set(candidates)
                & (set(self._ticket_candidates(conn, t)) | set(json.loads(t["reserved"])))
                for t in self._tickets(conn)
            )
            if len(free) < count or conflict:
                ticket_id = uuid.uuid4().hex
                conn.execute("INSERT INTO broker_ticket_origins VALUES (?,?)", (ticket_id, run_id))
                position = conn.execute(
                    "SELECT coalesce(max(position),0)+1 FROM broker_tickets"
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO broker_tickets "
                    "(ticket_id, principal, agent_id, issue_id, pool, device_id, count, ttl, position, state) "
                    "VALUES (?,?,?,?,?,?,?,?,?,'queued')",
                    (
                        ticket_id,
                        principal,
                        agent_id,
                        issue_id,
                        pool,
                        target or device_id,
                        count,
                        ttl,
                        position,
                    ),
                )
                conn.execute(
                    "INSERT INTO broker_ticket_wait VALUES (?,?,?,?)",
                    (ticket_id, purpose, now, json.dumps(binding, sort_keys=True)),
                )
                conn.execute(
                    "INSERT INTO broker_ticket_filters VALUES (?,?,?)", (ticket_id, model, api)
                )
                if starting:
                    conn.execute("INSERT INTO broker_startup_tickets VALUES (?)", (ticket_id,))
                self._schedule(conn, now, excluded=snapshot_state["failed"])
                holders = [self._view(conn, occupied[d]) for d in candidates if d in occupied]
                raise Refused(
                    "device_busy",
                    ticket=self._ticket_view(conn, ticket_id),
                    holder=min(holders, key=lambda g: g["expires_at"]) if holders else None,
                )
            response = self._grant(
                conn,
                now,
                principal,
                run_id,
                purpose,
                pool,
                ttl,
                free[:count],
                binding,
                agent_id=agent_id,
                issue_id=issue_id,
                starting=starting,
                snapshots=snapshot_state["snapshots"],
                snapshot_sample_bounds=(
                    snapshot_state["sample_starts"],
                    snapshot_state["sample_ends"],
                ),
            )
            self._record(conn, principal, run_id, idempotency_key, fingerprint, response)
            self._decide(entry, response)
        self.boundary("startup:committed" if starting else "acquire:committed")
        return response

    def _run_alive(self, binding):
        if binding["mode"] == "managed":
            return self.managed_runs is not None and self.managed_runs.alive(binding)
        return self.run_probe(binding)

    def _binding(self, binding, run_id, principal, agent_id, issue_id):
        binding = (
            dict(binding)
            if isinstance(binding, dict)
            else process_identity(os.getpid())
            if binding is None
            else {}
        )
        if binding.get("mode") == "managed":
            if self.managed_runs is None or set(binding) != {"mode", "binding_id"}:
                raise Refused("invalid_request")
            try:
                binding = self.managed_runs.resolve(
                    binding["binding_id"],
                    principal=principal,
                    agent_id=agent_id,
                    issue_id=issue_id,
                    run_id=run_id,
                )
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                raise Refused("run_not_live") from None
        elif binding.get("mode") == "local":
            if (
                set(binding) != {"mode", "pid", "process_start", "boot_id"}
                or type(binding["pid"]) is not int
                or binding["pid"] < 1
            ):
                raise Refused("invalid_request")
            self._text(binding["process_start"], binding["boot_id"])
            if not self.run_probe(binding):
                raise Refused("run_not_live")
        elif binding != {"mode": "remote"}:
            raise Refused("invalid_request")
        binding["run_id"] = run_id
        return binding

    def _run_budget(self, conn, now, principal, run_id, pool):
        held = conn.execute(
            "SELECT lease_id FROM broker_groups WHERE principal=? "
            "AND run_id=? AND state != 'released'",
            (principal, run_id),
        ).fetchone()
        if held:
            raise Refused("run_already_holds")
        budget = conn.execute(
            "SELECT * FROM broker_runs WHERE principal=? AND run_id=?", (principal, run_id)
        ).fetchone()
        started = budget["started_at"] if budget else now
        cap = 3600 if pool == "root" else 7200
        deadline = min(started + cap, budget["hard_deadline"]) if budget else now + cap
        if now >= deadline:
            raise Refused("hard_cap")
        return started, deadline

    def _grant(
        self,
        conn,
        now,
        principal,
        run_id,
        purpose,
        pool,
        ttl,
        devices,
        binding,
        *,
        agent_id,
        issue_id,
        starting=False,
        physical=None,
        snapshots=None,
        snapshot_sample_bounds=None,
    ):
        if self._admission.unavailable or not self._admission.audit_ok:
            raise Refused("admission_unavailable")
        self._require_authority(conn)
        proof = (
            self._startup_proof(
                conn, now, principal, agent_id, issue_id, run_id, binding, devices[0]
            )
            if starting
            else None
        )
        transfer = self._claim_transfer(conn, now, devices[0], proof) if proof else None
        consent, actor, actor_run_id = (
            (proof["claim_handoff"], principal, run_id) if transfer else (None, None, None)
        )
        if physical is not None:  # claim, consent and actor already verified by the caller
            transfer, consent, actor, actor_run_id = physical
        if set(devices) & self._admission.blocked and transfer is None:
            raise Refused("admission_unavailable")
        started, deadline = self._run_budget(conn, now, principal, run_id, pool)
        expiry = min(now + ttl, deadline)
        if not starting and self._admission.grants:
            if any(device not in self._admission.grants for device in devices):
                raise Refused("admission_unavailable")
            expiry = min(
                expiry, *(self._admission.grants[device]["expires_at"] for device in devices)
            )
            if expiry <= now:
                raise Refused("admission_unavailable")
        lease_id = uuid.uuid4().hex
        conn.execute("INSERT INTO broker_context VALUES (?,?,?)", (lease_id, agent_id, issue_id))
        conn.execute(
            "INSERT INTO broker_groups VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                lease_id,
                principal,
                run_id,
                purpose,
                started,
                expiry,
                ttl,
                deadline,
                "active",
                None,
                None,
            ),
        )
        for device_id in devices:
            device = self.registry.resolve(device_id)
            conn.execute(
                "INSERT INTO broker_devices VALUES (?,?,?,?,?)",
                (
                    lease_id,
                    device_id,
                    f"emulator-{device.console_port}" if starting else self.admitted[device_id],
                    int(device.restricted),
                    None,
                ),
            )
            self.boundary("acquire:device")
            if device_id in self._admission.grants:
                grant = self._admission.grants[device_id]
                conn.execute(
                    "INSERT INTO broker_claim_grants VALUES (?,?,?,?,?,?,?,?)",
                    (
                        lease_id,
                        device_id,
                        agent_id,
                        issue_id,
                        run_id,
                        grant["reference"],
                        now,
                        grant["expires_at"],
                    ),
                )
            if is_device_autoclean_scoped(device, pool=pool, binding=binding, starting=starting):
                if snapshots and device_id in snapshots:
                    conn.execute(
                        "INSERT INTO broker_snapshots VALUES (?,?,?,?)",
                        (
                            lease_id,
                            device_id,
                            now,
                            json.dumps(snapshots[device_id], sort_keys=True),
                        ),
                    )
                    clock_owner = getattr(self.snapshot_io, "__self__", None) or self.recovery_io
                    consume_clock = getattr(clock_owner, "consume_snapshot_clock", None)
                    clock_info = (
                        consume_clock(device_id, self.admitted[device_id])
                        if callable(consume_clock)
                        else None
                    )
                    if clock_info is not None:
                        (
                            device_epoch,
                            device_tz,
                            sample_host_before,
                            device_boot_id,
                            last_change_clock,
                            last_change_realtime,
                        ) = clock_info
                        sample_start = (
                            snapshot_sample_bounds[0].get(device_id)
                            if snapshot_sample_bounds is not None
                            else None
                        )
                        sample_end = (
                            snapshot_sample_bounds[1].get(device_id)
                            if snapshot_sample_bounds is not None
                            else None
                        )
                        if (
                            sample_start is not None
                            and sample_end is not None
                            and sample_start <= sample_host_before <= sample_end
                        ):
                            sample_host_time = sample_host_before
                        elif sample_start is not None:
                            sample_host_time = sample_start
                        else:
                            sample_host_time = now
                        conn.execute(
                            "INSERT INTO broker_snapshot_clocks VALUES (?,?,?,?,?,?,?,?,?)",
                            (
                                lease_id,
                                device_id,
                                sample_host_time,
                                now,
                                device_epoch,
                                device_tz,
                                device_boot_id,
                                last_change_clock,
                                last_change_realtime,
                            ),
                        )
                elif self.snapshot_io is not None:
                    raise Refused("snapshot_unavailable")
        self._used(conn, now, devices)
        conn.execute(
            "INSERT INTO broker_runs VALUES (?,?,?,?) ON CONFLICT(principal,run_id) "
            "DO UPDATE SET hard_deadline=excluded.hard_deadline",
            (principal, run_id, started, deadline),
        )
        conn.execute(
            "INSERT INTO broker_bindings VALUES (?,?,?,?)",
            (
                lease_id,
                json.dumps(binding, sort_keys=True),
                self._mono,
                self._mono + expiry - now,
            ),
        )
        conn.execute(
            "INSERT INTO broker_access VALUES (?,?,?)",
            (lease_id, "starting" if starting else "work", json.dumps(proof) if proof else None),
        )
        if not starting and binding["mode"] in {"local", "managed"}:
            grant_scoped = int(
                pool == "rig"
                and bool(devices)
                and all(
                    is_device_autoclean_scoped(
                        self.registry.resolve(d), pool=pool, binding=binding, starting=starting
                    )
                    for d in devices
                )
                and self.snapshot_io is not None
            )
            conn.execute(
                "INSERT INTO broker_run_identity VALUES (?,?,?,?,?,?)",
                (
                    lease_id,
                    binding["pid"],
                    binding["process_start"],
                    binding["boot_id"],
                    now,
                    grant_scoped,
                ),
            )
            # Ordinary run: journal the broker-attested root as the `work` manifest, so
            # fencing needs no leader-socket record-change. Unknown descendants or
            # forwards still fail closed in OwnedRecovery.fence.
            root = {
                "mode": "local",
                **{k: binding[k] for k in ("pid", "process_start", "boot_id")},
            }
            for device_id in devices:
                conn.execute(
                    "INSERT INTO broker_changes(lease_id,change) VALUES (?,?)",
                    (
                        lease_id,
                        json.dumps(
                            dict(
                                kind="work",
                                device_id=self._canonical(device_id) or device_id,
                                complete=True,
                                processes=[root],
                                forwards=[],
                            )
                        ),
                    ),
                )
        if transfer is not None:
            from device_lease.claims import transfer_claim

            transfer_claim(
                conn, transfer, consent, lease_id, now, actor=actor, actor_run_id=actor_run_id
            )
        response = self._view(conn, lease_id)
        return response
