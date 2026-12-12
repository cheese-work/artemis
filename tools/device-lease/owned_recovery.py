"""Concrete Linux owner recovery. No actions happen until an expired/released lease.

The owner records complete work manifests and undo intents through broker_changes
BEFORE execution. Missing manifests, unknown work or any failed readback quarantine.
This adapter accepts local bindings only. Neither successful cleanup nor TTL
releases a device.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import select
import signal
import sqlite3
import subprocess
import time

from broker import process_identity
from recovery import validate_app_change_sequence, validate_change

SETTINGS = {
    "brightness": ("system", "screen_brightness"),
    "screen_brightness": ("system", "screen_brightness"),
    "stay_on_while_plugged_in": ("global", "stay_on_while_plugged_in"),
}

DETECT_ONLY_SETTINGS = {
    "airplane_mode_on": ("global", "airplane_mode_on"),
    "wifi_on": ("global", "wifi_on"),
    "stay_on_while_plugged_in": ("global", "stay_on_while_plugged_in"),
    "screen_brightness": ("system", "screen_brightness"),
    "screen_off_timeout": ("system", "screen_off_timeout"),
    "auto_time": ("global", "auto_time"),
    "adb_enabled": ("global", "adb_enabled"),
}

_PACKAGE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
_SETTING_VALUE_RE = re.compile(r"-?\d+(?:\.\d+)?")
_TIME_RE = r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}"


def _parse_package_snapshot(dumpsys_text, package):
    pkg_header_re = re.compile(r"^\s*Package\s+\[([^\]]+)\]")
    in_active_packages = False
    in_target = False
    target_indent = 0
    version_code = None
    first_install = None
    last_update = None
    signer = None
    for raw_line in dumpsys_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            in_active_packages = stripped == "Packages:"
            in_target = False
            continue
        if not in_active_packages:
            continue
        header = pkg_header_re.match(raw_line)
        if header:
            in_target = header.group(1) == package
            target_indent = indent
            continue
        if in_target and indent <= target_indent:
            in_target = False
        if not in_target:
            continue
        if version_code is None:
            m_ver = re.search(r"\bversionCode=(\d+)\b", stripped)
            if m_ver:
                version_code = int(m_ver.group(1))
        if first_install is None:
            m_first = re.search(rf"\bfirstInstallTime=({_TIME_RE})\b", stripped)
            if m_first:
                dt = datetime.strptime(" ".join(m_first.group(1).split()), "%Y-%m-%d %H:%M:%S")
                first_install = dt.strftime("%Y-%m-%d %H:%M:%S")
        if last_update is None:
            m_last = re.search(rf"\blastUpdateTime=({_TIME_RE})\b", stripped)
            if m_last:
                dt = datetime.strptime(" ".join(m_last.group(1).split()), "%Y-%m-%d %H:%M:%S")
                last_update = dt.strftime("%Y-%m-%d %H:%M:%S")
        if signer is None and "PackageSignatures{" in stripped:
            m_sig = re.search(r"(?<!past )signatures:\[([^\]]+)\]", stripped)
            if m_sig is None and "signatures:[" not in stripped:
                m_sig = re.search(r"PackageSignatures\{[^}]*\[([^\]]+)\]", stripped)
            if m_sig and m_sig.group(1).strip():
                signer = m_sig.group(1).strip()
    if version_code is None or first_install is None or last_update is None or signer is None:
        raise ValueError(f"incomplete package snapshot for {package}")
    return {
        "versionCode": version_code,
        "firstInstallTime": first_install,
        "lastUpdateTime": last_update,
        "signer": signer,
    }


def _parse_account_count(dumpsys_text):
    counts = re.findall(r"^\s*Accounts:\s*(\d+)\s*$", dumpsys_text, flags=re.MULTILINE)
    if not counts:
        raise ValueError("unparseable account census")
    return sum(int(count) for count in counts)


def _active_package_version_code(dumpsys_text, package):
    import re

    pkg_header_re = re.compile(r"^\s*Package\s+\[([^\]]+)\]")
    version_re = re.compile(r"\bversionCode=(\d+)\b")
    in_active_packages = False
    in_target = False
    target_indent = 0
    for raw_line in dumpsys_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            in_active_packages = stripped == "Packages:"
            in_target = False
            continue
        if not in_active_packages:
            continue
        header = pkg_header_re.match(raw_line)
        if header:
            in_target = header.group(1) == package
            target_indent = indent
            continue
        if in_target and indent <= target_indent:
            in_target = False
        if in_target:
            m_ver = version_re.search(stripped)
            if m_ver:
                return int(m_ver.group(1))
    return None


class OwnedRecovery:
    def __init__(
        self, db_path, *, registry=None, adb="adb", multica="multica", monotonic=time.monotonic
    ):
        self.db_path, self.adb, self.multica, self.monotonic = (
            Path(db_path),
            adb,
            multica,
            monotonic,
        )
        self._fenced = set()
        self.registry = registry

    def _changes(self, group):
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT change FROM broker_changes WHERE lease_id=? ORDER BY seq",
                (group["lease_id"],),
            ).fetchall()
        changes = [json.loads(r[0]) for r in rows]
        for change in changes:
            validate_change(change)
        return changes

    @staticmethod
    def _identity(pid):
        try:
            return process_identity(pid)
        except (FileNotFoundError, ProcessLookupError):
            return None

    def _descendants(self, identity, *, allow_missing=False):
        if not identity or identity.get("mode") != "local":
            raise ValueError("local work binding required")
        expected = {k: identity[k] for k in ("mode", "pid", "process_start", "boot_id")}
        current = self._identity(identity["pid"])
        if current is None and allow_missing:
            return set()  # Only after this fence validated and stopped the root.
        if current != expected:
            raise ValueError("old root unavailable; orphaned work cannot be ruled out")
        parents = {}
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_text().rsplit(")", 1)[1].split()
                if fields[0] not in {"Z", "X"}:
                    parents[int(path.parent.name)] = int(fields[1])
            except (FileNotFoundError, ProcessLookupError):
                continue
        found, frontier = set(), {identity["pid"]}
        while frontier:
            frontier = {pid for pid, parent in parents.items() if parent in frontier} - found
            found.update(frontier)
        return found

    def _daemon_pid(self, timeout):
        result = subprocess.run(
            [self.multica, "daemon", "status", "--output", "json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
        payload = json.loads(result.stdout)
        if payload.get("status") != "running" or type(payload.get("pid")) is not int:
            raise ValueError("daemon identity unavailable")
        return payload["pid"]

    def _stop(self, identity, timeout):
        # pidfd pins the process, closing the identity-check/signal PID-reuse race.
        deadline = self.monotonic() + timeout
        fd = os.pidfd_open(identity["pid"])
        try:
            if self._identity(identity["pid"]) != identity:
                return False
            daemon = self._daemon_pid(max(0.001, deadline - self.monotonic()))
            if identity["pid"] in {1, os.getpid(), daemon} or self.monotonic() >= deadline:
                return False
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            waiter = select.poll()
            waiter.register(fd, select.POLLIN)
            return bool(waiter.poll(max(0, int((deadline - self.monotonic()) * 1000))))
        except ProcessLookupError:
            return True
        finally:
            os.close(fd)

    def _adb_endpoint(self, endpoint, args, timeout):
        if not isinstance(endpoint, str) or not endpoint or endpoint.startswith("-"):
            raise ValueError("invalid recovery endpoint")
        result = subprocess.run(
            [self.adb, "-s", endpoint, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
        return result.stdout

    def _adb(self, group, device_id, args, timeout):
        endpoints = {d["device_id"]: d["endpoint"] for d in group["devices"]}
        return self._adb_endpoint(endpoints[device_id], args, timeout)

    def _parse_forwards_output(self, data, device, endpoint, direction):
        result = {}
        for line in data.splitlines():
            if not line.strip():
                continue  # adb prints a newline even when the list is empty.
            fields = line.split()
            if len(fields) != 3:
                raise ValueError("invalid forward census")
            serial, local, remote = fields
            resolved = self.registry.resolve(serial) if self.registry is not None else None
            if direction == "forward" and resolved is None and serial not in {device, endpoint}:
                raise ValueError("unknown forward identity")
            if (
                direction == "reverse"
                or serial in {device, endpoint}
                or (resolved is not None and resolved.device_id == device)
            ):
                if local in result:
                    raise ValueError("ambiguous forward")
                result[local] = remote
        return result

    def _forwards(self, group, device, direction, timeout):
        data = self._adb(group, device, [direction, "--list"], timeout)
        endpoint = next(d["endpoint"] for d in group["devices"] if d["device_id"] == device)
        return self._parse_forwards_output(data, device, endpoint, direction)

    def snapshot(self, device_id, endpoint, *, timeout=15):
        """Capture grant-time device state; fail closed on any failed or partial read."""
        deadline = self.monotonic() + timeout

        def remaining():
            left = deadline - self.monotonic()
            if left <= 0:
                raise TimeoutError("snapshot timeout")
            return left

        pm_output = self._adb_endpoint(
            endpoint, ["shell", "pm", "list", "packages", "-3"], remaining()
        )
        package_names = []
        for raw_line in pm_output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("package:"):
                raise ValueError("invalid third-party package listing")
            pkg = line[len("package:") :]
            if not _PACKAGE_NAME_RE.fullmatch(pkg):
                raise ValueError("invalid package name")
            package_names.append(pkg)
        packages = {}
        for pkg in sorted(set(package_names)):
            dump = self._adb_endpoint(endpoint, ["shell", "dumpsys", "package", pkg], remaining())
            packages[pkg] = _parse_package_snapshot(dump, pkg)
        settings = {}
        for key, (namespace, name) in DETECT_ONLY_SETTINGS.items():
            raw = self._adb_endpoint(
                endpoint, ["shell", "settings", "get", namespace, name], remaining()
            ).strip()
            if raw == "null":
                settings[key] = None
            elif _SETTING_VALUE_RE.fullmatch(raw):
                settings[key] = raw
            else:
                raise ValueError(f"unparseable setting {key}")
        account_count = _parse_account_count(
            self._adb_endpoint(endpoint, ["shell", "dumpsys", "account"], remaining())
        )
        forwards = {
            direction: self._parse_forwards_output(
                self._adb_endpoint(endpoint, [direction, "--list"], remaining()),
                device_id,
                endpoint,
                direction,
            )
            for direction in ("forward", "reverse")
        }
        return {
            "packages": packages,
            "settings": settings,
            "account_count": account_count,
            "forwards": forwards,
        }

    def fence_startup(self, group, *, timeout):
        """Fence a startup-origin AVD without ADB or userdata mutations."""
        from startup import LinuxStartupIO, _journal, pinned_device

        deadline = self.monotonic() + timeout

        def remaining():
            value = deadline - self.monotonic()
            if value <= 0:
                raise TimeoutError()
            return value

        proof = group["startup"]
        device = pinned_device(self.registry, proof)
        if [(item["device_id"], item["endpoint"]) for item in group["devices"]] != [
            (device.device_id, f"emulator-{device.console_port}")
        ]:
            return False
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT generation,grant_ref,state,journal FROM broker_launches WHERE lease_id=?",
                (group["lease_id"],),
            ).fetchone()
        changes = self._changes(group)
        identities = []
        if row is not None:
            generation, grant, state, journal = row
            if (generation, grant) != (
                proof["generation"],
                proof["grant"]["reference"],
            ) or state not in {"paused", "executing"}:
                return False
            journal = _journal(json.loads(journal))
            identities = [journal["child"], journal["worker"]]
            if not changes or changes[0] != dict(
                kind="work",
                device_id=device.device_id,
                complete=True,
                processes=[journal["worker"], journal["child"]],
                forwards=[],
            ):
                return False

        def resource_users():
            remaining()
            sockets = LinuxStartupIO.socket_owners()
            return (
                LinuxStartupIO.resource_users(device)
                | sockets.get(device.console_port, set())
                | sockets.get(device.adb_port, set())
            )

        owned = {identity["pid"] for identity in identities}
        if resource_users() - owned:
            return False
        if owned:
            if owned & {1, os.getpid(), self._daemon_pid(remaining()), group["binding"]["pid"]}:
                return False
            for identity in identities:
                current = self._identity(identity["pid"])
                if current is not None and (
                    current != identity or self._descendants(identity) - owned
                ):
                    return False
            for identity in identities:
                if self._identity(identity["pid"]) is not None and not self._stop(
                    identity, remaining()
                ):
                    return False
            if any(self._identity(pid) is not None for pid in owned):
                return False
        return (
            not resource_users()
            and group["access_phase"] == "starting"
            and len(changes) == bool(identities)
            and remaining() > 0
        )

    def fence(self, group, *, timeout):
        deadline = self.monotonic() + timeout

        def remaining():
            value = deadline - self.monotonic()
            if value <= 0:
                raise TimeoutError()
            return value

        try:
            remaining()
            changes = self._changes(group)
            # The broker journals a root-only manifest at grant; an owner-recorded one
            # for the same device is later in the journal and supersedes it.
            work = list({c["device_id"]: c for c in changes if c["kind"] == "work"}.values())
            devices = {d["device_id"] for d in group["devices"]}
            if (
                group["binding"].get("mode") not in {"local", "managed"}
                or {w["device_id"] for w in work} != devices
                or len(work) != len(devices)
            ):
                return False
            identities = {}
            for item in work:
                for identity in item["processes"]:
                    if identity["pid"] in identities and identities[identity["pid"]] != identity:
                        return False
                    identities[identity["pid"]] = identity
            root = {
                "mode": "local",
                **{k: group["binding"][k] for k in ("pid", "process_start", "boot_id")},
            }
            if identities.get(root["pid"]) != root:
                return False
            daemon = self._daemon_pid(remaining())
            if set(identities) & {1, os.getpid(), daemon}:
                return False
            if self._descendants(root) - identities.keys():
                return False
            # Validate EVERY identity and descendant before the first signal.
            for pid, identity in identities.items():
                current = self._identity(pid)
                if current is not None and current != identity:
                    return False
                if current is not None and self._descendants(identity) - identities.keys():
                    return False
            for identity in identities.values():
                if (
                    self._identity(identity["pid"]) is not None
                    and self._stop(identity, remaining()) is not True
                ):
                    return False
            if any(self._identity(pid) is not None for pid in identities):
                return False
            if self._descendants(root, allow_missing=True):
                return False
            for item in work:
                device = item["device_id"]
                for direction in ("forward", "reverse"):
                    allowed = {
                        f["local"]: f["remote"]
                        for f in item["forwards"]
                        if f["direction"] == direction
                    }
                    actual = self._forwards(group, device, direction, remaining())
                    if any(allowed.get(local) != remote for local, remote in actual.items()):
                        return False
                    for local in actual:
                        self._adb(group, device, [direction, "--remove", local], remaining())
                    if self._forwards(group, device, direction, remaining()):
                        return False
            remaining()
            self._fenced.add(group["lease_id"])
            return True
        except Exception:
            return False

    def undo(self, group, change, *, timeout):
        deadline = self.monotonic() + timeout

        def adb(args):
            left = deadline - self.monotonic()
            if left <= 0:
                raise TimeoutError()
            return self._adb(group, change["device_id"], args, left).strip()

        try:
            validate_change(change)
            recorded = self._changes(group)
            if (
                timeout <= 0
                or change not in recorded
                or change["device_id"] not in {d["device_id"] for d in group["devices"]}
            ):
                return False
            if change["kind"] in {"app", "app_preserve"}:
                prefix = []
                for item in recorded:
                    validate_app_change_sequence(prefix, item)
                    prefix.append(item)
            if change["kind"] == "work":
                return group["lease_id"] in self._fenced  # Only after confirmed fencing.
            if change["kind"] == "setting":
                namespace, name = SETTINGS[change["name"]]  # Fixed allowlist; no shell fragments.
                before, after = change["before"], change["after"]
                current = adb(["shell", "settings", "get", namespace, name])
                if current == (before if before is not None else "null"):
                    return True
                if current != (after if after is not None else "null"):
                    return False
                if before is None:
                    adb(["shell", "settings", "delete", namespace, name])
                elif before.isdecimal():
                    adb(["shell", "settings", "put", namespace, name, before])
                else:
                    return False
                return adb(["shell", "settings", "get", namespace, name]) == (
                    before if before is not None else "null"
                )
            if change["kind"] == "app":
                import re

                package = change["package"]
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package):
                    return False
                marker = "package:" + package

                def packages():
                    lines = adb(["shell", "pm", "list", "packages", package]).splitlines()
                    if any(
                        not re.fullmatch(
                            r"package:[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", line
                        )
                        for line in lines
                    ):
                        raise ValueError("invalid package census")
                    return lines

                if marker not in packages():
                    return True
                if adb(["uninstall", package]) != "Success":
                    return False
                return marker not in packages()
            if change["kind"] == "app_preserve":
                import re

                package = change["package"]
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package):
                    return False
                chain = [
                    item
                    for item in recorded
                    if item["kind"] == "app_preserve"
                    and item["device_id"] == change["device_id"]
                    and item["package"] == package
                ]
                if not chain:
                    return False
                lines = adb(["shell", "pm", "list", "packages", package]).splitlines()
                if any(
                    not re.fullmatch(
                        r"package:[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", line
                    )
                    for line in lines
                ):
                    return False
                present = ("package:" + package) in lines
                latest = chain[-1]
                if not present:
                    return latest["was_installed"] is False
                adb(["shell", "am", "force-stop", package])
                observed_version = _active_package_version_code(
                    adb(["shell", "dumpsys", "package", package]), package
                )
                if observed_version is None:
                    return False
                allowed_versions = {latest["target_version_code"]}
                if latest["was_installed"] and latest["before_version_code"] is not None:
                    allowed_versions.add(latest["before_version_code"])
                return observed_version in allowed_versions
            # A legacy HOME intent lacks comparable state. Never claim a successful no-op.
            return False
        except Exception:
            return False
