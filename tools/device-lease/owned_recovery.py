"""Concrete Linux owner recovery. No actions happen until an expired/released lease.

The owner records complete work manifests and undo intents through broker_changes
BEFORE execution. Missing manifests, unknown work or any failed readback quarantine.
This adapter accepts local bindings only. Neither successful cleanup nor TTL
releases a device.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import select
import signal
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
import zlib

from broker import is_autoclean_scoped, process_identity, validate_snapshot
from recovery import validate_app_change_sequence, validate_change

SETTINGS = {
    "brightness": ("system", "screen_brightness"),
    "screen_brightness": ("system", "screen_brightness"),
    "stay_on_while_plugged_in": ("global", "stay_on_while_plugged_in"),
}

RESTORE_SETTINGS = (
    ("screen_brightness", ("system", "screen_brightness")),
    ("stay_on_while_plugged_in", ("global", "stay_on_while_plugged_in")),
)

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
_PACKAGE_LINE_RE = re.compile(r"package:[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
_SETTING_VALUE_RE = re.compile(r"-?\d+(?:\.\d+)?")
_TIME_RE = r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}"
_TZ_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
_BOOT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ALARM_CLOCK_CHANGE_RE = re.compile(r"\bmLastTimeChangeClockTime=(-?\d+)(?:=|\s|$)")
_ALARM_REALTIME_VALUE_RE = re.compile(r"--|[+-]?(?:\d+(?:d|h|m|s|ms))+|\d+")
_ALARM_REALTIME_CHANGE_RE = re.compile(
    rf"\bmLastTimeChangeRealtime=({_ALARM_REALTIME_VALUE_RE.pattern})(?=\s|$)"
)
_MAX_CLOCK_DRIFT_SECONDS = 5.0
_APK_SIG_BLOCK_MAGIC = b"APK Sig Block 42"
_APK_SIG_V2_ID = 0x7109871A
_APK_SIG_V3_ID = 0xF05368C0
_APK_V1_SIG_RE = re.compile(r"^META-INF/[^/]+\.(?:RSA|DSA|EC)$", re.IGNORECASE)
_PKCS7_SIGNED_DATA_OID = b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02"
_PM_USER_LINE_RE = re.compile(r"^\s*UserInfo\{(\d+):[^}]*\}(?:\s+.*)?$")
_USER_HEADER_RE = re.compile(r"^User\s+(?:UserInfo\{(\d+):[^}]+\}|(\d+))\s*:\s*$")
_ACCOUNTS_COUNT_RE = re.compile(r"^\s*Accounts:\s*(\d+)\s*$")
_ACCOUNT_ENTRY_RE = re.compile(r"^\s*Account\s+\{.*\}\s*$")
_ACCOUNT_ERROR_RE = re.compile(
    r"^\s*(?:ERROR\b|Error:|Exception\b|Failure\b|Can't find service:|java\.|android\.)",
    re.IGNORECASE,
)


def _read_der_tlv(buf, offset):
    if offset >= len(buf):
        raise ValueError("truncated DER element")
    start = offset
    tag = buf[offset]
    offset += 1
    if tag & 0x1F == 0x1F or offset >= len(buf):
        raise ValueError("unsupported or truncated DER tag")
    length = buf[offset]
    offset += 1
    if length & 0x80:
        num_octets = length & 0x7F
        if num_octets == 0 or num_octets > 4 or offset + num_octets > len(buf):
            raise ValueError("invalid DER length")
        length = int.from_bytes(buf[offset : offset + num_octets], "big")
        offset += num_octets
    end = offset + length
    if end > len(buf):
        raise ValueError("truncated DER value")
    return tag, buf[offset:end], buf[start:end], end


def _parse_pkcs7_certs(pkcs7_bytes):
    tag, content, _, end = _read_der_tlv(pkcs7_bytes, 0)
    if tag != 0x30 or end != len(pkcs7_bytes):
        raise ValueError("invalid PKCS#7 ContentInfo")
    pos = 0
    oid_tag, oid, _, pos = _read_der_tlv(content, pos)
    if oid_tag != 0x06 or oid != _PKCS7_SIGNED_DATA_OID:
        raise ValueError("not PKCS#7 SignedData")
    wrap_tag, wrap_val, _, pos = _read_der_tlv(content, pos)
    if wrap_tag != 0xA0 or pos != len(content):
        raise ValueError("invalid PKCS#7 SignedData wrapper")
    sd_tag, sd_val, _, sd_end = _read_der_tlv(wrap_val, 0)
    if sd_tag != 0x30 or sd_end != len(wrap_val):
        raise ValueError("invalid PKCS#7 SignedData sequence")
    sp = 0
    digests = []
    while sp < len(sd_val):
        ctag, cval, _, sp = _read_der_tlv(sd_val, sp)
        if ctag == 0xA0:
            cp = 0
            while cp < len(cval):
                cert_tag, _, cert_raw, cp = _read_der_tlv(cval, cp)
                if cert_tag != 0x30:
                    raise ValueError("invalid X.509 certificate in PKCS#7")
                digests.append(hashlib.sha256(cert_raw).hexdigest())
    if not digests:
        raise ValueError("missing certificates in PKCS#7")
    return digests


def _parse_v2_v3_signer_certs(block_bytes):
    if len(block_bytes) < 4:
        raise ValueError("truncated APK v2/v3 block")
    signers_len = struct.unpack_from("<I", block_bytes, 0)[0]
    if signers_len == 0 or 4 + signers_len != len(block_bytes):
        raise ValueError("invalid APK v2/v3 signers length")
    digests = []
    spos = 4
    while spos < len(block_bytes):
        if spos + 4 > len(block_bytes):
            raise ValueError("truncated APK signer prefix")
        signer_len = struct.unpack_from("<I", block_bytes, spos)[0]
        spos += 4
        if signer_len < 4 or spos + signer_len > len(block_bytes):
            raise ValueError("invalid APK signer length")
        signer = block_bytes[spos : spos + signer_len]
        spos += signer_len
        sd_len = struct.unpack_from("<I", signer, 0)[0]
        if sd_len < 8 or 4 + sd_len > len(signer):
            raise ValueError("invalid APK signed_data length")
        sd = signer[4 : 4 + sd_len]
        dig_len = struct.unpack_from("<I", sd, 0)[0]
        if 8 + dig_len > len(sd):
            raise ValueError("invalid APK digests length")
        certs_len = struct.unpack_from("<I", sd, 4 + dig_len)[0]
        cpos = 8 + dig_len
        certs_end = cpos + certs_len
        if certs_len == 0 or certs_end > len(sd):
            raise ValueError("invalid APK certificates length")
        signer_certs = []
        while cpos < certs_end:
            if cpos + 4 > certs_end:
                raise ValueError("truncated APK certificate prefix")
            cert_len = struct.unpack_from("<I", sd, cpos)[0]
            cpos += 4
            if cert_len == 0 or cpos + cert_len > certs_end:
                raise ValueError("invalid APK certificate length")
            cert_der = sd[cpos : cpos + cert_len]
            cpos += cert_len
            ctag, _, _, cend = _read_der_tlv(cert_der, 0)
            if ctag != 0x30 or cend != len(cert_der):
                raise ValueError("invalid DER certificate in APK signature block")
            signer_certs.append(hashlib.sha256(cert_der).hexdigest())
        digests.append(signer_certs[0])
    if not digests:
        raise ValueError("no signers in APK v2/v3 block")
    return digests


def _find_apk_signing_blocks(fh, file_size):
    tail_size = min(file_size, 65535 + 22)
    if tail_size < 22:
        raise ValueError("truncated APK")
    fh.seek(file_size - tail_size)
    tail = fh.read(tail_size)
    cd_off = None
    eocd_pos = 0
    search_end = len(tail)
    while True:
        pos = tail.rfind(b"PK\x05\x06", 0, search_end)
        if pos < 0:
            raise ValueError("missing ZIP EOCD")
        if pos + 22 <= len(tail):
            comment_len = struct.unpack_from("<H", tail, pos + 20)[0]
            if pos + 22 + comment_len == len(tail):
                cd_off = struct.unpack_from("<I", tail, pos + 16)[0]
                eocd_pos = pos
                break
        search_end = pos
    if cd_off == 0xFFFFFFFF or cd_off > file_size - tail_size + eocd_pos:
        raise ValueError("invalid ZIP central directory offset")
    if cd_off < 24:
        return {}
    fh.seek(cd_off - 24)
    footer = fh.read(24)
    if len(footer) != 24 or footer[8:] != _APK_SIG_BLOCK_MAGIC:
        return {}
    size_footer = struct.unpack_from("<Q", footer, 0)[0]
    if size_footer < 24 or cd_off < 8 + size_footer:
        raise ValueError("corrupt APK signing block size")
    block_start = cd_off - 8 - size_footer
    fh.seek(block_start)
    block = fh.read(cd_off - block_start)
    size_header = struct.unpack_from("<Q", block, 0)[0]
    if size_header != size_footer:
        raise ValueError("mismatched APK signing block sizes")
    blocks = {}
    pos = 8
    end_pairs = len(block) - 24
    while pos < end_pairs:
        if pos + 12 > end_pairs:
            raise ValueError("truncated APK signing block pair")
        pair_len, pair_id = struct.unpack_from("<QI", block, pos)
        if pair_len < 4 or pos + 8 + pair_len > end_pairs:
            raise ValueError("invalid APK signing block pair length")
        pair_val = block[pos + 12 : pos + 8 + pair_len]
        if pair_id in (_APK_SIG_V2_ID, _APK_SIG_V3_ID):
            if pair_id in blocks:
                raise ValueError("duplicate APK signing scheme block")
            blocks[pair_id] = pair_val
        pos += 8 + pair_len
    return blocks


def _apk_signer_sha256s(apk_path):
    path = Path(apk_path)
    try:
        with zipfile.ZipFile(path, "r") as zf:
            file_size = path.stat().st_size
            with path.open("rb") as fh:
                blocks = _find_apk_signing_blocks(fh, file_size)
            if _APK_SIG_V3_ID in blocks:
                digests = _parse_v2_v3_signer_certs(blocks[_APK_SIG_V3_ID])
            elif _APK_SIG_V2_ID in blocks:
                digests = _parse_v2_v3_signer_certs(blocks[_APK_SIG_V2_ID])
            else:
                v1_entries = [name for name in zf.namelist() if _APK_V1_SIG_RE.fullmatch(name)]
                if not v1_entries:
                    raise ValueError(f"unsigned APK: {path}")
                digests = []
                for entry in sorted(v1_entries):
                    digests.extend(_parse_pkcs7_certs(zf.read(entry)))
    except (zipfile.BadZipFile, struct.error, EOFError, zlib.error) as exc:
        raise ValueError(f"corrupt APK: {path}") from exc
    if not digests:
        raise ValueError(f"no signing certificate found in {path}")
    return ",".join(sorted(set(digests)))


def _parse_third_party_packages(pm_output):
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
    return sorted(set(package_names))


def _parse_device_tz(raw_offset):
    match = _TZ_OFFSET_RE.fullmatch(raw_offset.strip())
    if not match:
        raise ValueError(f"invalid device timezone offset: {raw_offset!r}")
    sign, hours, minutes = match.groups()
    hh, mm = int(hours), int(minutes)
    if hh > 23 or mm > 59:
        raise ValueError(f"invalid device timezone offset: {raw_offset!r}")
    delta = timedelta(hours=hh, minutes=mm)
    return timezone(-delta if sign == "-" else delta)


def _parse_device_clock(raw_output):
    parts = raw_output.strip().split()
    if len(parts) != 2 or not re.fullmatch(r"\d+", parts[0]):
        raise ValueError(f"invalid device clock output: {raw_output!r}")
    device_epoch = int(parts[0])
    tz_str = parts[1]
    _parse_device_tz(tz_str)
    return device_epoch, tz_str


def _parse_boot_id(raw_output):
    boot_id = raw_output.strip()
    if (
        not boot_id
        or "\n" in boot_id
        or _ACCOUNT_ERROR_RE.match(boot_id)
        or not _BOOT_ID_RE.fullmatch(boot_id)
    ):
        raise ValueError(f"invalid device boot_id: {raw_output!r}")
    return boot_id


def _parse_alarm_clock_state(alarm_output):
    lines = [line.strip() for line in alarm_output.splitlines() if line.strip()]
    if not lines or _ACCOUNT_ERROR_RE.match(lines[0]):
        raise ValueError("error in dumpsys alarm output")
    clock_matches = _ALARM_CLOCK_CHANGE_RE.findall(alarm_output)
    rt_matches = _ALARM_REALTIME_CHANGE_RE.findall(alarm_output)
    if len(clock_matches) != 1 or len(rt_matches) != 1:
        raise ValueError("missing or ambiguous time-change state in dumpsys alarm")
    return int(clock_matches[0]), rt_matches[0]


def _parse_pm_paths(pm_output, package):
    paths = []
    for raw_line in pm_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("package:"):
            raise ValueError(f"invalid package path output for {package}")
        remote_path = line[len("package:") :].strip()
        if (
            not remote_path
            or not remote_path.startswith("/")
            or any(ch.isspace() for ch in remote_path)
            or ".." in PurePosixPath(remote_path).parts
        ):
            raise ValueError(f"unsafe package path for {package}")
        paths.append(remote_path)
    if not paths:
        raise ValueError(f"missing package path for {package}")
    for path in paths:
        if PurePosixPath(path).name == "base.apk":
            return path
    return paths[0]


def _parse_package_snapshot(dumpsys_text, package):
    pkg_header_re = re.compile(r"^\s*Package\s+\[([^\]]+)\]")
    in_active_packages = False
    in_target = False
    target_indent = 0
    version_code = None
    first_install = None
    last_update = None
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
    if version_code is None or first_install is None or last_update is None:
        raise ValueError(f"incomplete package snapshot for {package}")
    return {
        "versionCode": version_code,
        "firstInstallTime": first_install,
        "lastUpdateTime": last_update,
    }


def _parse_pm_users(pm_users_output):
    saw_header = False
    user_ids = set()
    for raw_line in pm_users_output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _ACCOUNT_ERROR_RE.match(raw_line):
            raise ValueError("error in user census")
        if not saw_header:
            if stripped != "Users:":
                raise ValueError("missing Users header in pm list users")
            saw_header = True
            continue
        match = _PM_USER_LINE_RE.match(raw_line)
        if not match:
            raise ValueError("malformed user entry in pm list users")
        user_id = match.group(1)
        if user_id in user_ids:
            raise ValueError("duplicate user entry in pm list users")
        user_ids.add(user_id)
    if not saw_header or not user_ids:
        raise ValueError("incomplete user census")
    return user_ids


def _parse_account_count(dumpsys_text, *, expected_users=None):
    total = 0
    seen_users = set()
    in_user = False
    declared_count = None
    observed_accounts = 0
    accounts_indent = 0
    in_accounts_block = False

    def finalize_user():
        nonlocal total
        if not in_user:
            return
        if declared_count is None or observed_accounts != declared_count:
            raise ValueError("incomplete user section in account census")
        total += declared_count

    for raw_line in dumpsys_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if _ACCOUNT_ERROR_RE.match(raw_line):
            raise ValueError("error in account census")
        user_match = _USER_HEADER_RE.match(raw_line) if indent == 0 else None
        if user_match:
            finalize_user()
            user_id = user_match.group(1) or user_match.group(2)
            if user_id in seen_users:
                raise ValueError("duplicate user section in account census")
            seen_users.add(user_id)
            in_user = True
            declared_count = None
            observed_accounts = 0
            accounts_indent = 0
            in_accounts_block = False
            continue
        if indent == 0 and stripped.startswith("User"):
            raise ValueError("malformed user header in account census")
        if not in_user:
            raise ValueError("unexpected output before user section in account census")
        count_match = _ACCOUNTS_COUNT_RE.match(raw_line)
        if count_match:
            if declared_count is not None:
                raise ValueError("duplicate Accounts line in user section")
            declared_count = int(count_match.group(1))
            accounts_indent = indent
            in_accounts_block = True
            continue
        if in_accounts_block:
            if indent > accounts_indent and _ACCOUNT_ENTRY_RE.match(raw_line):
                observed_accounts += 1
                if declared_count is None or observed_accounts > declared_count:
                    raise ValueError("account count mismatch in user section")
                continue
            if stripped.startswith("Account {"):
                raise ValueError("malformed account entry in user section")
            if declared_count is None or observed_accounts != declared_count:
                raise ValueError("incomplete accounts list in user section")
            in_accounts_block = False
        elif stripped.startswith("Account {"):
            raise ValueError("unexpected account entry outside Accounts section")
    finalize_user()
    if not seen_users:
        raise ValueError("unparseable account census")
    if expected_users is not None and seen_users != set(expected_users):
        raise ValueError("missing or unexpected user section in account census")
    return total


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
        self,
        db_path,
        *,
        registry=None,
        adb="adb",
        multica="multica",
        monotonic=time.monotonic,
        clock=time.time,
    ):
        self.db_path, self.adb, self.multica, self.monotonic, self.clock = (
            Path(db_path),
            adb,
            multica,
            monotonic,
            clock,
        )
        self._fenced = set()
        self.registry = registry
        self._snapshot_clocks = {}
        self._clock_lock = threading.Lock()

    def consume_snapshot_clock(self, device_id, endpoint):
        with self._clock_lock:
            return self._snapshot_clocks.pop((device_id, endpoint), None)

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

    def snapshot(self, device_id, endpoint, *, timeout=60):
        """Capture grant-time device state; fail closed on any failed or partial read."""
        deadline = self.monotonic() + timeout

        def remaining():
            left = deadline - self.monotonic()
            if left <= 0:
                raise TimeoutError("snapshot timeout")
            return left

        boot_id_before = _parse_boot_id(
            self._adb_endpoint(
                endpoint, ["shell", "cat", "/proc/sys/kernel/random/boot_id"], remaining()
            )
        )
        alarm_before = _parse_alarm_clock_state(
            self._adb_endpoint(endpoint, ["shell", "dumpsys", "alarm"], remaining())
        )
        pm_output = self._adb_endpoint(
            endpoint, ["shell", "pm", "list", "packages", "-3"], remaining()
        )
        package_names = _parse_third_party_packages(pm_output)
        packages = {}
        for pkg in package_names:
            dump = self._adb_endpoint(endpoint, ["shell", "dumpsys", "package", pkg], remaining())
            pkg_info = _parse_package_snapshot(dump, pkg)
            remote_apk = _parse_pm_paths(
                self._adb_endpoint(endpoint, ["shell", "pm", "path", pkg], remaining()), pkg
            )
            with tempfile.TemporaryDirectory() as tmp_dir:
                local_apk = Path(tmp_dir) / "base.apk"
                self._adb_endpoint(endpoint, ["pull", remote_apk, str(local_apk)], remaining())
                if not local_apk.is_file() or local_apk.stat().st_size == 0:
                    raise ValueError(f"failed to pull apk for {pkg}")
                pkg_info["signer"] = _apk_signer_sha256s(local_apk)
            packages[pkg] = pkg_info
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
        expected_users = _parse_pm_users(
            self._adb_endpoint(endpoint, ["shell", "pm", "list", "users"], remaining())
        )
        account_count = _parse_account_count(
            self._adb_endpoint(endpoint, ["shell", "dumpsys", "account"], remaining()),
            expected_users=expected_users,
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
        sample_host_before = self.clock()
        device_epoch, device_tz = _parse_device_clock(
            self._adb_endpoint(endpoint, ["shell", "date", "+%s %z"], remaining())
        )
        boot_id_after = _parse_boot_id(
            self._adb_endpoint(
                endpoint, ["shell", "cat", "/proc/sys/kernel/random/boot_id"], remaining()
            )
        )
        alarm_after = _parse_alarm_clock_state(
            self._adb_endpoint(endpoint, ["shell", "dumpsys", "alarm"], remaining())
        )
        if boot_id_before != boot_id_after or alarm_before != alarm_after:
            raise ValueError(f"device boot or clock changed during snapshot for {device_id}")
        last_change_clock, last_change_realtime = alarm_after
        with self._clock_lock:
            self._snapshot_clocks[(device_id, endpoint)] = (
                device_epoch,
                device_tz,
                sample_host_before,
                boot_id_after,
                last_change_clock,
                last_change_realtime,
            )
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

    def _load_snapshots(self, group):
        if self.registry is None or not is_autoclean_scoped(group, self.registry):
            raise ValueError("group not autoclean scoped")
        devices = group.get("devices") or []
        with sqlite3.connect(self.db_path) as conn:
            rows = {
                r[0]: (r[1], json.loads(r[2]))
                for r in conn.execute(
                    "SELECT device_id, captured_at, snapshot FROM broker_snapshots WHERE lease_id=?",
                    (group["lease_id"],),
                ).fetchall()
            }
            clock_rows = {
                r[0]: (r[1], r[2], r[3], r[4], r[5], r[6], r[7])
                for r in conn.execute(
                    "SELECT device_id, sample_host_time, grant_host_time, device_epoch, "
                    "device_tz, device_boot_id, last_time_change_clock, "
                    "last_time_change_realtime FROM broker_snapshot_clocks WHERE lease_id=?",
                    (group["lease_id"],),
                ).fetchall()
            }
        snapshots = {}
        for device in devices:
            device_id = device["device_id"]
            if device_id not in rows:
                raise ValueError(f"missing grant snapshot for {device_id}")
            captured_at, snap = rows[device_id]
            if type(captured_at) not in (int, float) or not math.isfinite(captured_at):
                raise ValueError(f"invalid snapshot timestamp for {device_id}")
            validate_snapshot(snap)
            clock_basis = clock_rows.get(device_id)
            if clock_basis is not None:
                (
                    sample_host_time,
                    grant_host_time,
                    device_epoch,
                    device_tz,
                    device_boot_id,
                    last_change_clock,
                    last_change_realtime,
                ) = clock_basis
                if (
                    type(sample_host_time) not in (int, float)
                    or not math.isfinite(sample_host_time)
                    or type(grant_host_time) not in (int, float)
                    or not math.isfinite(grant_host_time)
                    or type(device_epoch) is not int
                    or device_epoch < 0
                    or not isinstance(device_tz, str)
                    or not isinstance(device_boot_id, str)
                    or type(last_change_clock) is not int
                    or not isinstance(last_change_realtime, str)
                    or not _ALARM_REALTIME_VALUE_RE.fullmatch(last_change_realtime)
                ):
                    raise ValueError(f"invalid grant clock basis for {device_id}")
                _parse_device_tz(device_tz)
                _parse_boot_id(device_boot_id)
            snapshots[device_id] = (captured_at, snap, clock_basis)
        return snapshots

    def _clean_device_snapshot(
        self, group, device_id, captured_at, snap, clock_basis, host_now, remaining
    ):
        pm_output = self._adb(
            group, device_id, ["shell", "pm", "list", "packages", "-3"], remaining()
        )
        current_packages = _parse_third_party_packages(pm_output)
        snap_packages = snap["packages"]
        extra_packages = [pkg for pkg in current_packages if pkg not in snap_packages]
        if extra_packages:
            if clock_basis is None:
                raise ValueError(f"missing grant clock basis for {device_id}")
            (
                sample_host_time,
                grant_host_time,
                grant_device_epoch,
                grant_device_tz,
                grant_boot_id,
                grant_change_clock,
                grant_change_realtime,
            ) = clock_basis
            clean_host_now = self.clock() if host_now is None else host_now
            clean_boot_id = _parse_boot_id(
                self._adb(
                    group,
                    device_id,
                    ["shell", "cat", "/proc/sys/kernel/random/boot_id"],
                    remaining(),
                )
            )
            clean_change_clock, clean_change_realtime = _parse_alarm_clock_state(
                self._adb(group, device_id, ["shell", "dumpsys", "alarm"], remaining())
            )
            if (
                clean_boot_id != grant_boot_id
                or (grant_change_clock, grant_change_realtime) != (0, "0")
                or (clean_change_clock, clean_change_realtime) != (0, "0")
            ):
                raise ValueError(f"device boot or clock change detected for {device_id}")
            clean_device_epoch, clean_device_tz = _parse_device_clock(
                self._adb(group, device_id, ["shell", "date", "+%s %z"], remaining())
            )
            grant_tz = _parse_device_tz(grant_device_tz)
            clean_tz = _parse_device_tz(clean_device_tz)
            if clean_tz != grant_tz:
                raise ValueError(f"device timezone changed for {device_id}")
            grant_delay = grant_host_time - sample_host_time
            device_elapsed = clean_device_epoch - grant_device_epoch
            host_elapsed = clean_host_now - sample_host_time
            if (
                grant_delay < 0
                or device_elapsed < 0
                or host_elapsed < grant_delay
                or abs(device_elapsed - host_elapsed) > _MAX_CLOCK_DRIFT_SECONDS
            ):
                raise ValueError(f"device clock uncertainty for {device_id}")
            observed_forward_drift = max(0.0, device_elapsed - host_elapsed)
            grant_device_bound = grant_device_epoch + math.ceil(
                grant_delay + observed_forward_drift
            )
            to_uninstall = []
            for pkg in extra_packages:
                dump = self._adb(
                    group, device_id, ["shell", "dumpsys", "package", pkg], remaining()
                )
                pkg_info = _parse_package_snapshot(dump, pkg)
                install_ts = int(
                    datetime.strptime(pkg_info["firstInstallTime"], "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=grant_tz)
                    .timestamp()
                )
                if install_ts <= grant_device_bound or install_ts > clean_device_epoch:
                    raise ValueError(f"ambiguous, future, or pre-grant install time for {pkg}")
                to_uninstall.append(pkg)
            for pkg in to_uninstall:
                if (
                    self._adb(group, device_id, ["uninstall", pkg], remaining()).strip()
                    != "Success"
                ):
                    raise RuntimeError(f"failed to uninstall {pkg}")
                post_lines = [
                    line.strip()
                    for line in self._adb(
                        group, device_id, ["shell", "pm", "list", "packages", pkg], remaining()
                    ).splitlines()
                    if line.strip()
                ]
                if any(not _PACKAGE_LINE_RE.fullmatch(line) for line in post_lines):
                    raise ValueError(f"invalid package readback for {pkg}")
                if f"package:{pkg}" in post_lines:
                    raise RuntimeError(f"package still installed after uninstall: {pkg}")

        for key, (namespace, name) in RESTORE_SETTINGS:
            before = snap["settings"][key]
            expected = before if before is not None else "null"
            current = self._adb(
                group, device_id, ["shell", "settings", "get", namespace, name], remaining()
            ).strip()
            if not current or _ACCOUNT_ERROR_RE.match(current):
                raise ValueError(f"failed reading setting {key}")
            if current == expected:
                continue
            if before is None:
                self._adb(
                    group, device_id, ["shell", "settings", "delete", namespace, name], remaining()
                )
            elif _SETTING_VALUE_RE.fullmatch(before):
                self._adb(
                    group,
                    device_id,
                    ["shell", "settings", "put", namespace, name, before],
                    remaining(),
                )
            else:
                raise ValueError(f"invalid snapshot setting value for {key}")
            readback = self._adb(
                group, device_id, ["shell", "settings", "get", namespace, name], remaining()
            ).strip()
            if readback != expected:
                raise RuntimeError(f"failed restoring setting {key}")

    def clean_snapshot(self, group, *, timeout, host_now=None):
        deadline = self.monotonic() + timeout

        def remaining():
            left = deadline - self.monotonic()
            if left <= 0:
                raise TimeoutError()
            return left

        try:
            remaining()
            snapshots = self._load_snapshots(group)
            for device in group["devices"]:
                device_id = device["device_id"]
                captured_at, snap, clock_basis = snapshots[device_id]
                self._clean_device_snapshot(
                    group, device_id, captured_at, snap, clock_basis, host_now, remaining
                )
            return True
        except Exception:
            return False
