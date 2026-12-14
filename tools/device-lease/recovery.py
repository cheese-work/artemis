"""Trusted recovery composition. Adapters are owner-supplied; no device commands here."""

import inspect
import json
import sqlite3


def validate_change(change):
    from broker import Refused

    if not isinstance(change, dict) or not isinstance(change.get("device_id"), str):
        raise Refused("invalid_change")
    fields = {
        "setting": {"kind", "device_id", "name", "before", "after"},
        "app": {"kind", "device_id", "package", "installed_by_run", "allowed_remove"},
        "app_preserve": {
            "kind",
            "device_id",
            "package",
            "was_installed",
            "before_version_code",
            "target_version_code",
            "target_sha256",
            "allowed_remove",
        },
        "home": {"kind", "device_id", "allowed"},
        "work": {"kind", "device_id", "complete", "processes", "forwards"},
    }
    kind = change.get("kind")
    if not isinstance(kind, str) or kind not in fields or set(change) != fields[kind]:
        raise Refused("invalid_change")
    if kind == "work":
        import re

        if (
            change["complete"] is not True
            or not isinstance(change["processes"], list)
            or not isinstance(change["forwards"], list)
            or len(change["processes"]) > 100
            or len(change["forwards"]) > 100
        ):
            raise Refused("invalid_change")
        seen = set()
        for identity in change["processes"]:
            if (
                not isinstance(identity, dict)
                or set(identity) != {"mode", "pid", "process_start", "boot_id"}
                or identity["mode"] != "local"
                or type(identity["pid"]) is not int
                or identity["pid"] < 2
                or any(
                    not isinstance(identity[k], str) or not identity[k].strip()
                    for k in ("process_start", "boot_id")
                )
                or identity["pid"] in seen
            ):
                raise Refused("invalid_change")
            seen.add(identity["pid"])
        seen = set()
        for forward in change["forwards"]:
            if (
                not isinstance(forward, dict)
                or set(forward) != {"direction", "local", "remote"}
                or forward["direction"] not in {"forward", "reverse"}
                or any(
                    not isinstance(forward[k], str)
                    or not re.fullmatch(r"tcp:[1-9][0-9]{0,4}", forward[k])
                    or int(forward[k][4:]) > 65535
                    for k in ("local", "remote")
                )
                or (forward["direction"], forward["local"]) in seen
            ):
                raise Refused("invalid_change")
            seen.add((forward["direction"], forward["local"]))
    if kind == "app" and (
        change["installed_by_run"] is not True or change["allowed_remove"] is not True
    ):
        raise Refused("cleanup_forbidden")
    if kind == "app_preserve":
        import re

        if change["allowed_remove"] is not False:
            raise Refused("cleanup_forbidden")
        if type(change["was_installed"]) is not bool:
            raise Refused("invalid_change")
        if type(change["target_version_code"]) is not int or change["target_version_code"] < 0:
            raise Refused("invalid_change")
        if change["was_installed"]:
            if type(change["before_version_code"]) is not int or change["before_version_code"] < 0:
                raise Refused("invalid_change")
            if change["target_version_code"] < change["before_version_code"]:
                raise Refused("cleanup_forbidden")
        elif change["before_version_code"] is not None:
            raise Refused("invalid_change")
        pkg = change["package"]
        if (
            not isinstance(pkg, str)
            or not pkg.strip()
            or len(pkg) > 200
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", pkg)
        ):
            raise Refused("invalid_change")
        sha = change["target_sha256"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise Refused("invalid_change")
    if kind == "home" and change["allowed"] is not True:
        raise Refused("cleanup_forbidden")
    if kind in {"setting", "app"}:
        name = change["name"] if kind == "setting" else change["package"]
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise Refused("invalid_change")
    if kind == "setting" and any(
        v is not None and not isinstance(v, str) for v in (change["before"], change["after"])
    ):
        raise Refused("invalid_change")


def validate_app_change_sequence(existing_changes, new_change):
    """Enforce per-(device_id, package) non-removal and monotonic version invariants."""
    from broker import Refused

    validate_change(new_change)
    if new_change["kind"] not in {"app", "app_preserve"}:
        return
    same_pkg = [
        item
        for item in existing_changes
        if isinstance(item, dict)
        and item.get("kind") in {"app", "app_preserve"}
        and item.get("device_id") == new_change["device_id"]
        and item.get("package") == new_change["package"]
    ]
    if any(item["kind"] != new_change["kind"] for item in same_pkg):
        raise Refused("cleanup_forbidden")
    if new_change["kind"] == "app_preserve" and same_pkg:
        prev = same_pkg[-1]
        if prev["was_installed"] and not new_change["was_installed"]:
            raise Refused("cleanup_forbidden")
        if new_change["was_installed"]:
            allowed_before = {prev["target_version_code"]}
            if prev["was_installed"] and prev["before_version_code"] is not None:
                allowed_before.add(prev["before_version_code"])
            if new_change["before_version_code"] not in allowed_before:
                raise Refused("cleanup_forbidden")


def recover_pending(broker):
    """Fence first, undo recorded intents only, then HOLD for leader verification.

    fence(group, timeout=seconds) must deny connections, revoke credentials, close
    ALL streams, stop ONLY tracked old-run work/reverse forwards, and confirm it.
    undo(group, change, timeout=seconds) must be idempotent and compare current vs
    recorded values before restoring. No broad reset, uninstall or HOME fallback.
    Adapters must honor the supplied remaining deadline; uncertainty returns False.
    """
    broker._text(broker.recovery_owner, broker.ops_issue)
    with broker.transaction(allow_audit_failure=True) as (conn, now):
        pending = [
            broker._view(conn, r[0])
            for r in conn.execute(
                "SELECT lease_id FROM broker_groups WHERE state IN ('fencing','cleaning')"
            ).fetchall()
        ]
    for group in pending:
        lease_id = group["lease_id"]
        state = group["state"]
        try:
            with sqlite3.connect(broker.db_path) as conn:
                deadline = conn.execute(
                    "SELECT deadline_mono FROM broker_recovery_deadlines WHERE lease_id=?",
                    (lease_id,),
                ).fetchone()
                has_snapshot = (
                    conn.execute(
                        "SELECT 1 FROM broker_snapshots WHERE lease_id=? LIMIT 1",
                        (lease_id,),
                    ).fetchone()
                    is not None
                )
                identity_row = conn.execute(
                    "SELECT pid, process_start, boot_id, autoclean_scoped "
                    "FROM broker_run_identity WHERE lease_id=?",
                    (lease_id,),
                ).fetchone()
                last_run_ended = conn.execute(
                    "SELECT result FROM broker_fence_steps "
                    "WHERE lease_id=? AND step='run_ended' ORDER BY seq DESC LIMIT 1",
                    (lease_id,),
                ).fetchone()

            grant_scoped = (
                group["startup"] is None
                and group["recovery_owner"] is None
                and isinstance(group["binding"], dict)
                and group["binding"].get("mode") in {"local", "managed"}
                and (
                    (identity_row is not None and bool(identity_row[3]))
                    or (identity_row is None and has_snapshot)
                )
            )
            if state == "fencing" and has_snapshot and grant_scoped:
                identity = (
                    {
                        "pid": identity_row[0],
                        "process_start": identity_row[1],
                        "boot_id": identity_row[2],
                    }
                    if identity_row is not None
                    else None
                )
                liveness = broker.run_root_liveness(identity)
                if liveness != "ended":
                    if last_run_ended is None or last_run_ended[0] != liveness:
                        broker.record_fence_step(lease_id, "run_ended", liveness)
                    if broker.clock() >= group["expires_at"] + 900:
                        broker.recovery(
                            lease_id,
                            state,
                            "quarantine",
                            recovery_owner=broker.recovery_owner,
                            ops_issue=broker.ops_issue,
                            check_name="quiescence",
                        )
                        broker.finish_reconcile(lease_id)
                    continue
                if last_run_ended is None or last_run_ended[0] != "ended":
                    broker.record_fence_step(lease_id, "run_ended", "ended", refresh_deadline=True)
                    with sqlite3.connect(broker.db_path) as conn:
                        deadline = conn.execute(
                            "SELECT deadline_mono FROM broker_recovery_deadlines WHERE lease_id=?",
                            (lease_id,),
                        ).fetchone()

            def remaining():
                return deadline[0] - broker.monotonic() if deadline else 0

            startup = group["startup"] is not None
            if startup:
                if (
                    remaining() <= 0
                    or broker.recovery_io.fence_startup(group, timeout=remaining()) is not True
                    or remaining() <= 0
                ):
                    raise RuntimeError("AVD fence or cleanup unconfirmed")
            elif (
                broker.recovery_io.fence(group, timeout=max(0.001, remaining())) is not True
                or remaining() <= 0
            ):
                raise RuntimeError("fence unconfirmed")
            if state != "fencing":
                raise RuntimeError("interrupted cleanup uncertain")
            broker.recovery(lease_id, state, "cleaning")
            state = "cleaning"
            if not startup:
                with sqlite3.connect(broker.db_path) as conn:
                    has_snapshot = (
                        conn.execute(
                            "SELECT 1 FROM broker_snapshots WHERE lease_id=? LIMIT 1",
                            (lease_id,),
                        ).fetchone()
                        is not None
                    )
                    changes = [
                        json.loads(r[0])
                        for r in conn.execute(
                            "SELECT change FROM broker_changes WHERE lease_id=? ORDER BY seq DESC",
                            (lease_id,),
                        )
                    ]
                from broker import is_autoclean_scoped

                if is_autoclean_scoped(group, broker.registry) and (
                    broker.snapshot_io is not None or has_snapshot
                ):
                    clean_snapshot = getattr(broker.recovery_io, "clean_snapshot", None)
                    if not callable(clean_snapshot) or remaining() <= 0:
                        raise RuntimeError("snapshot cleanup unconfirmed")
                    clean_kwargs = {"timeout": remaining()}
                    if "host_now" in inspect.signature(clean_snapshot).parameters:
                        clean_kwargs["host_now"] = broker.clock()
                    if clean_snapshot(group, **clean_kwargs) is not True:
                        raise RuntimeError("snapshot cleanup unconfirmed")
                else:
                    for change in changes:
                        validate_change(change)
                        if (
                            remaining() <= 0
                            or broker.recovery_io.undo(group, change, timeout=remaining())
                            is not True
                        ):
                            raise RuntimeError("cleanup unconfirmed")
            # R1's independent device-state comparison runs after all recorded undo.
            # Legacy local adapters have no raw-remote attestation contract.
            verify_state = getattr(broker.recovery_io, "verify_state", None)
            if group["binding"].get("mode") == "remote" and not callable(verify_state):
                raise RuntimeError("remote release attestation unavailable")
            if verify_state is not None and (
                remaining() <= 0 or verify_state(group, timeout=remaining()) is not True
            ):
                raise RuntimeError("release attestation unconfirmed")
            if remaining() <= 0:
                raise RuntimeError("cleanup overdue")
            broker.recovery(lease_id, state, "verifying")
        except Exception:
            broker.recovery(
                lease_id,
                state,
                "quarantine",
                recovery_owner=broker.recovery_owner,
                ops_issue=broker.ops_issue,
            )
        broker.finish_reconcile(lease_id)
