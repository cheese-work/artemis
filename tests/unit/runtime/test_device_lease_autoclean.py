"""D2a grant-time snapshot and rig autoclean scope tests (CHE-12516 / CHE-12410)."""

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools/device-lease"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import compose
import test_device_lease_broker as fixtures
import test_device_lease_managed_runs as managed_fixture
import broker as broker_mod
from broker import (
    Broker,
    Device,
    DeviceRegistry,
    Refused,
    is_autoclean_scoped,
    process_identity,
    validate_snapshot,
)
from managed_runs import ManagedRuns
from owned_recovery import OwnedRecovery

_FIXTURE_APK = ROOT / "packages/smartqa-fixture/smartqa-fixture.apk"
_FIXTURE_SIGNER_SHA256 = "7b76b9a7d018130d9c6b752edab40c6cde27b15199853e954e3f7a0ae42b9dc4"


def _der_tlv(tag, value):
    length = len(value)
    if length < 0x80:
        len_bytes = bytes([length])
    else:
        raw_len = length.to_bytes((length.bit_length() + 7) // 8, "big")
        len_bytes = bytes([0x80 | len(raw_len)]) + raw_len
    return bytes([tag]) + len_bytes + value


def _build_pkcs7_certs(certs_der):
    oid = _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
    signed_data = _der_tlv(
        0x30,
        _der_tlv(0x02, b"\x01")
        + _der_tlv(0x31, b"")
        + _der_tlv(0x30, _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x01"))
        + _der_tlv(0xA0, b"".join(certs_der))
        + _der_tlv(0x31, b""),
    )
    return _der_tlv(0x30, oid + _der_tlv(0xA0, signed_data))


def _u32_lp(data):
    return struct.pack("<I", len(data)) + data


def _build_signed_apk(certs_der, *, scheme="v2", corrupt_sig_block=False, corrupt_pkcs7=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"manifest")
        if scheme == "v1":
            rsa = b"not-asn1" if corrupt_pkcs7 else _build_pkcs7_certs(certs_der)
            zf.writestr("META-INF/CERT.RSA", rsa)
    zip_bytes = buf.getvalue()
    if scheme in ("unsigned", "v1"):
        return zip_bytes
    block_id = 0x7109871A if scheme == "v2" else 0xF05368C0
    if corrupt_sig_block:
        pair_val = struct.pack("<I", 9999) + b"\x00\x00"
    else:
        signers_blob = b"".join(
            _u32_lp(
                _u32_lp(
                    _u32_lp(b"") + _u32_lp(_u32_lp(c)) + struct.pack("<II", 24, 35) + _u32_lp(b"")
                )
                + _u32_lp(b"")
                + _u32_lp(b"")
            )
            for c in certs_der
        )
        pair_val = _u32_lp(signers_blob)
    pair = struct.pack("<QI", 4 + len(pair_val), block_id) + pair_val
    block_size = 8 + len(pair) + 8 + 16
    sig_block = (
        struct.pack("<Q", block_size - 8)
        + pair
        + struct.pack("<Q", block_size - 8)
        + b"APK Sig Block 42"
    )
    eocd_off = zip_bytes.rfind(b"PK\x05\x06")
    cd_off = struct.unpack_from("<I", zip_bytes, eocd_off + 16)[0]
    new_cd_off = cd_off + len(sig_block)
    new_eocd = (
        zip_bytes[eocd_off : eocd_off + 16]
        + struct.pack("<I", new_cd_off)
        + zip_bytes[eocd_off + 20 :]
    )
    return zip_bytes[:cd_off] + sig_block + zip_bytes[cd_off:eocd_off] + new_eocd


def _dumpsys_package(
    package,
    *,
    version_code=42,
    first_install="2026-12-10 08:00:00",
    last_update="2026-12-11 09:30:00",
    signatures="PackageSignatures{1a2b3c4d version:3, past signatures:[], signatures:[cafe1234]}",
):
    return (
        "Packages:\n"
        f"  Package [{package}] (deadbeef):\n"
        f"    versionCode={version_code} minSdk=24 targetSdk=35\n"
        f"    firstInstallTime={first_install}\n"
        f"    lastUpdateTime={last_update}\n"
        f"    signatures={signatures}\n"
        "Hidden system packages:\n"
        f"  Package [{package}] (factory):\n"
        "    versionCode=1 minSdk=24 targetSdk=35\n"
    )


def _alarm_dump(
    *,
    last_change_clock=0,
    last_change_clock_label="1970-01-01 07:00:00.000",
    last_change_realtime="0",
    now_rtc=1765526400000,
    now_elapsed="+1h00m00s000ms",
):
    return (
        "Current Alarm Manager state:\n"
        f"  nowRTC={now_rtc}=2026-12-12 15:00:00.000 nowELAPSED={now_elapsed}\n"
        f"  mLastTimeChangeClockTime={last_change_clock}={last_change_clock_label} "
        f"mLastTimeChangeRealtime={last_change_realtime}\n"
    )


def _fake_adb_responder(
    *,
    packages=None,
    dumpsys_packages=None,
    apk_paths=None,
    pm_path_outputs=None,
    apk_bytes=None,
    pm_users_output=None,
    settings=None,
    account_output=None,
    forward_output="\n",
    reverse_output="\n",
    date_output="1765526400 +0700",
    boot_id="boot-rig-1",
    alarm_output=None,
):
    packages = ["com.example.app"] if packages is None else packages
    dumpsys_packages = (
        {pkg: _dumpsys_package(pkg) for pkg in packages}
        if dumpsys_packages is None
        else dumpsys_packages
    )
    apk_paths = (
        {pkg: f"/data/app/~~1/{pkg}-1==/base.apk" for pkg in packages}
        if apk_paths is None
        else apk_paths
    )
    pm_path_outputs = {} if pm_path_outputs is None else pm_path_outputs
    default_apk = _FIXTURE_APK.read_bytes()
    apk_bytes = {} if apk_bytes is None else apk_bytes
    if pm_users_output is None:
        pm_users_output = "Users:\n\tUserInfo{0:Owner:c13} running\n"
    default_settings = {
        ("global", "airplane_mode_on"): "0",
        ("global", "wifi_on"): "1",
        ("global", "stay_on_while_plugged_in"): "3",
        ("system", "screen_brightness"): "128",
        ("system", "screen_off_timeout"): "60000",
        ("global", "auto_time"): "1",
        ("global", "adb_enabled"): "1",
    }
    if settings is not None:
        default_settings.update(settings)
    if account_output is None:
        account_output = (
            "User UserInfo{0:Owner:c13}:\n"
            "  Accounts: 2\n"
            "    Account {name=secret.user@gmail.com, type=com.google}\n"
            "    Account {name=work@example.com, type=com.example}\n"
        )
    if alarm_output is None:
        alarm_output = _alarm_dump()

    def adb(endpoint, args, timeout):
        if args == ["shell", "pm", "list", "packages", "-3"]:
            return "".join(f"package:{pkg}\n" for pkg in packages)
        if args == ["shell", "pm", "list", "users"]:
            return pm_users_output
        if args[:3] == ["shell", "dumpsys", "package"] and len(args) == 4:
            return dumpsys_packages[args[3]]
        if args[:3] == ["shell", "pm", "path"] and len(args) == 4:
            pkg = args[3]
            if pkg in pm_path_outputs:
                return pm_path_outputs[pkg]
            return f"package:{apk_paths[pkg]}\n"
        if len(args) == 3 and args[0] == "pull":
            remote_path, local_dest = args[1], Path(args[2])
            payload = apk_bytes.get(remote_path)
            if payload is None:
                pkg = next((p for p, rp in apk_paths.items() if rp == remote_path), None)
                payload = apk_bytes.get(pkg, default_apk) if pkg is not None else default_apk
            local_dest.write_bytes(payload)
            return f"{remote_path}: 1 file pulled.\n"
        if args[:3] == ["shell", "settings", "get"] and len(args) == 5:
            return default_settings[(args[3], args[4])] + "\n"
        if args == ["shell", "dumpsys", "account"]:
            return account_output
        if args == ["forward", "--list"]:
            return forward_output
        if args == ["reverse", "--list"]:
            return reverse_output
        if args == ["shell", "date", "+%s %z"]:
            return date_output + "\n"
        if args == ["shell", "cat", "/proc/sys/kernel/random/boot_id"]:
            return boot_id + "\n"
        if args == ["shell", "dumpsys", "alarm"]:
            return alarm_output
        raise AssertionError(f"unexpected adb args: {args}")

    return adb


class AutocleanSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "leases.db"
        self.now = 100_000.0
        self.claim_guard = threading.RLock()
        self.registry = DeviceRegistry(
            [
                Device(
                    "rig-1", ("usb-rig-1",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device(
                    "rig-2", ("usb-rig-2",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device("root-1", pool="root", restricted=False, identity_confirmed=True),
                Device(
                    "restricted-rig",
                    ("usb-restricted",),
                    pool="rig",
                    restricted=True,
                    identity_confirmed=True,
                    restricted_policy="che-2129",
                ),
            ]
        )
        self.recovery = OwnedRecovery(self.path, registry=self.registry)
        self.broker = Broker(
            self.path,
            self.registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            admitted={"rig-1": "usb-rig-1", "rig-2": "usb-rig-2", "root-1": "root-1"},
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            recovery_io=self.recovery,
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
            snapshot_io=self.recovery.snapshot,
        )

    def take(self, **changes):
        request = dict(
            principal="agent",
            run_id="run-1",
            purpose="CHE-fixture",
            pool="rig",
            count=1,
            ttl=300,
            idempotency_key="take-1",
        )
        request.update(changes)
        return self.broker.acquire(**request)

    def snapshots_in_db(self):
        with sqlite3.connect(self.path) as conn:
            rows = conn.execute(
                "SELECT lease_id, device_id, captured_at, snapshot FROM broker_snapshots ORDER BY device_id"
            ).fetchall()
        return [
            {
                "lease_id": r[0],
                "device_id": r[1],
                "captured_at": r[2],
                "snapshot": json.loads(r[3]),
            }
            for r in rows
        ]

    def test_snapshot_stores_packages_settings_account_count_and_forwards(self):
        adb = _fake_adb_responder(
            forward_output="usb-rig-1 tcp:18888 tcp:18888\n",
            reverse_output="usb-rig-1 tcp:9000 tcp:9001\n",
        )
        seen_writer_lock_free = []

        def checked_adb(endpoint, args, timeout):
            with sqlite3.connect(self.path, timeout=0) as conn:
                conn.execute("BEGIN IMMEDIATE")
                seen_writer_lock_free.append(True)
            return adb(endpoint, args, timeout)

        with patch.object(self.recovery, "_adb_endpoint", side_effect=checked_adb):
            group = self.take(device_id="rig-1")
            # Idempotent replay must not re-run snapshot I/O.
            self.assertEqual(self.take(device_id="rig-1"), group)

        self.assertTrue(seen_writer_lock_free)
        rows = self.snapshots_in_db()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lease_id"], group["lease_id"])
        self.assertEqual(rows[0]["device_id"], "rig-1")
        snap = rows[0]["snapshot"]
        self.assertEqual(
            snap["packages"],
            {
                "com.example.app": {
                    "versionCode": 42,
                    "firstInstallTime": "2026-12-10 08:00:00",
                    "lastUpdateTime": "2026-12-11 09:30:00",
                    "signer": _FIXTURE_SIGNER_SHA256,
                }
            },
        )
        self.assertEqual(
            snap["settings"],
            {
                "airplane_mode_on": "0",
                "wifi_on": "1",
                "stay_on_while_plugged_in": "3",
                "screen_brightness": "128",
                "screen_off_timeout": "60000",
                "auto_time": "1",
                "adb_enabled": "1",
            },
        )
        self.assertEqual(snap["account_count"], 2)
        self.assertNotIn("secret.user@gmail.com", json.dumps(snap))
        self.assertNotIn("work@example.com", json.dumps(snap))
        self.assertEqual(
            snap["forwards"],
            {
                "forward": {"tcp:18888": "tcp:18888"},
                "reverse": {"tcp:9000": "tcp:9001"},
            },
        )

    def test_snapshot_distinguishes_certificates_with_identical_hashcode_and_supports_v1_v2_v3(
        self,
    ):
        cert_a = _der_tlv(0x30, _der_tlv(0x02, b"\x01") + _der_tlv(0x02, b"\x0a"))
        cert_b = _der_tlv(0x30, _der_tlv(0x02, b"\x01") + _der_tlv(0x02, b"\x0b"))
        cert_c = _der_tlv(0x30, _der_tlv(0x02, b"\x01") + _der_tlv(0x02, b"\x0c"))
        packages = ["com.example.v2", "com.example.v3", "com.example.v1", "com.example.dual"]
        # Deliberately reuse identical 32-bit hashCode ("cafe1234") in dumpsys for all packages.
        dumpsys_packages = {pkg: _dumpsys_package(pkg) for pkg in packages}
        apk_paths = {pkg: f"/data/app/~~1/{pkg}/base.apk" for pkg in packages}
        apk_bytes = {
            "com.example.v2": _build_signed_apk([cert_a], scheme="v2"),
            "com.example.v3": _build_signed_apk([cert_b], scheme="v3"),
            "com.example.v1": _build_signed_apk([cert_c], scheme="v1"),
            "com.example.dual": _build_signed_apk([cert_b, cert_a], scheme="v2"),
        }
        pm_path_outputs = {
            "com.example.v2": (
                "package:/data/app/~~1/com.example.v2/split_config.arm64_v8a.apk\n"
                "package:/data/app/~~1/com.example.v2/base.apk\n"
            )
        }
        adb = _fake_adb_responder(
            packages=packages,
            dumpsys_packages=dumpsys_packages,
            apk_paths=apk_paths,
            pm_path_outputs=pm_path_outputs,
            apk_bytes=apk_bytes,
        )
        with patch.object(self.recovery, "_adb_endpoint", side_effect=adb):
            self.take(device_id="rig-1", idempotency_key="certs-1")
        snap = self.snapshots_in_db()[0]["snapshot"]
        sha_a = hashlib.sha256(cert_a).hexdigest()
        sha_b = hashlib.sha256(cert_b).hexdigest()
        sha_c = hashlib.sha256(cert_c).hexdigest()
        self.assertEqual(snap["packages"]["com.example.v2"]["signer"], sha_a)
        self.assertEqual(snap["packages"]["com.example.v3"]["signer"], sha_b)
        self.assertEqual(snap["packages"]["com.example.v1"]["signer"], sha_c)
        self.assertEqual(
            snap["packages"]["com.example.dual"]["signer"], ",".join(sorted([sha_a, sha_b]))
        )
        self.assertNotEqual(sha_a, sha_b)

        # Broker validate_snapshot must reject short 32-bit Signature.hashCode strings.
        bad_snap = json.loads(json.dumps(snap))
        bad_snap["packages"]["com.example.v2"]["signer"] = "cafe1234"
        with self.assertRaises(ValueError):
            validate_snapshot(bad_snap)

    def test_snapshot_multiuser_account_census_and_partial_error_rejection(self):
        multi_user_output = (
            "User UserInfo{0:Owner:c13}:\n"
            "  Accounts: 2\n"
            "    Account {name=secret.user@gmail.com, type=com.google}\n"
            "    Account {name=work@example.com, type=com.example}\n"
            "\n"
            "  AccountId, Action_Type, Timestamp, Legacy_Message, Account_Type, Data\n"
            "  Times:\n"
            "\n"
            "  Active Syncs: 0\n"
            "  RegisteredServicesCache:\n"
            "    ServiceInfo: AuthenticatorDescription {type=com.google}\n"
            "User UserInfo{10:Work profile:1030}:\n"
            "  Accounts: 1\n"
            "    Account {name=corp@company.com, type=com.google}\n"
            "\n"
            "  Active Syncs: 0\n"
        )
        multi_pm_users = (
            "Users:\n\tUserInfo{0:Owner:c13} running\n\tUserInfo{10:Work profile:1030} running\n"
        )
        adb = _fake_adb_responder(pm_users_output=multi_pm_users, account_output=multi_user_output)
        with patch.object(self.recovery, "_adb_endpoint", side_effect=adb):
            self.take(device_id="rig-1", idempotency_key="multiuser-ok")
        rows = self.snapshots_in_db()
        self.assertEqual(len(rows), 1)
        snap = rows[0]["snapshot"]
        self.assertEqual(snap["account_count"], 3)
        raw_snap = json.dumps(snap)
        self.assertNotIn("secret.user@gmail.com", raw_snap)
        self.assertNotIn("work@example.com", raw_snap)
        self.assertNotIn("corp@company.com", raw_snap)

        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_groups SET state='released'")
            conn.execute("DELETE FROM broker_snapshots")

        # Missing an expected user (e.g., user 10 omitted by truncated dumpsys account) refuses grant.
        truncated_after_user_0 = "User 0:\n  Accounts: 0\n"
        with patch.object(
            self.recovery,
            "_adb_endpoint",
            side_effect=_fake_adb_responder(
                pm_users_output=multi_pm_users, account_output=truncated_after_user_0
            ),
        ):
            with self.assertRaises(Refused) as caught_missing:
                self.take(
                    device_id="rig-1",
                    run_id="run-acc-missing-user",
                    issue_id="CHE-acc-missing-user",
                    idempotency_key="acc-missing-user",
                )
            self.assertEqual(caught_missing.exception.code, "device_busy")
            missing_ticket = caught_missing.exception.details["ticket"]
            self.assertEqual(missing_ticket["state"], "queued")
            self.broker.cancel_ticket(
                ticket_id=missing_ticket["ticket_id"],
                principal="agent",
                agent_id="agent",
                issue_id=missing_ticket["issue_id"],
            )
        self.assertEqual(self.snapshots_in_db(), [])

        bad_account_dumps = {
            "user_10_error": "User 0:\n  Accounts: 2\nUser 10:\n  ERROR\n",
            "user_10_error_after_full_user_0": (
                "User UserInfo{0:Owner:c13}:\n"
                "  Accounts: 2\n"
                "    Account {name=a@gmail.com, type=com.google}\n"
                "    Account {name=b@gmail.com, type=com.example}\n"
                "User UserInfo{10:Work:1030}:\n"
                "  ERROR\n"
            ),
            "trailing_error_after_accounts": (
                "User 0:\n"
                "  Accounts: 1\n"
                "    Account {name=a@gmail.com, type=com.google}\n"
                "  Error: failed reading sync adapters\n"
            ),
            "truncated_account_lines": (
                "User 0:\n  Accounts: 2\n    Account {name=only.one@gmail.com, type=com.google}\n"
            ),
            "missing_accounts_count": "User 0:\n  Active Syncs: 0\n",
            "accounts_without_user_header": (
                "  Accounts: 1\n    Account {name=a@gmail.com, type=com.google}\n"
            ),
            "malformed_user_header": "User broken header:\n  Accounts: 0\n",
        }
        for label, bad_dump in bad_account_dumps.items():
            with self.subTest(label=label):
                with patch.object(
                    self.recovery,
                    "_adb_endpoint",
                    side_effect=_fake_adb_responder(account_output=bad_dump),
                ):
                    with self.assertRaises(Refused) as caught:
                        self.take(
                            device_id="rig-1",
                            run_id=f"run-acc-{label}",
                            issue_id=f"CHE-acc-{label}",
                            idempotency_key=f"acc-{label}",
                        )
                    self.assertEqual(caught.exception.code, "device_busy")
                    ticket = caught.exception.details["ticket"]
                    self.assertEqual(ticket["state"], "queued")
                    self.broker.cancel_ticket(
                        ticket_id=ticket["ticket_id"],
                        principal="agent",
                        agent_id="agent",
                        issue_id=ticket["issue_id"],
                    )
                self.assertEqual(self.snapshots_in_db(), [])

    def test_snapshot_failure_or_unparseable_output_never_grants_that_phone(self):
        bad_outputs = {
            "pm_error": {"shell_pm": "Error: package service died\n"},
            "pm_users_error": {"pm_users": "Error: user service died\n"},
            "pm_users_empty": {"pm_users": "Users:\n"},
            "pm_users_malformed": {"pm_users": "Users:\n\tUserInfo{broken\n"},
            "missing_user_10": {
                "pm_users": "Users:\n\tUserInfo{0:Owner:c13} running\n\tUserInfo{10:Work:1030}\n",
                "account": "User 0:\n  Accounts: 0\n",
            },
            "missing_version_code": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    firstInstallTime=2026-12-10 08:00:00\n"
                    "    lastUpdateTime=2026-12-11 09:30:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "missing_first_install": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    versionCode=1 minSdk=24\n"
                    "    lastUpdateTime=2026-12-11 09:30:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "missing_last_update": {
                "dumpsys_pkg": (
                    "Packages:\n"
                    "  Package [com.example.app] (x):\n"
                    "    versionCode=1 minSdk=24\n"
                    "    firstInstallTime=2026-12-10 08:00:00\n"
                    "    signatures=PackageSignatures{1 [abcd]}\n"
                )
            },
            "pm_path_error": {"pm_path": "Error: failed to resolve path\n"},
            "pm_path_empty": {"pm_path": "\n"},
            "pm_path_traversal": {"pm_path": "package:/data/app/../evil.apk\n"},
            "pm_path_relative": {"pm_path": "package:base.apk\n"},
            "pull_empty_file": {"apk_bytes": b""},
            "invalid_apk_zip": {"apk_bytes": b"not-a-zip"},
            "unsigned_apk": {"apk_bytes": _build_signed_apk([], scheme="unsigned")},
            "corrupt_v2_sig_block": {
                "apk_bytes": _build_signed_apk([], scheme="v2", corrupt_sig_block=True)
            },
            "corrupt_v1_pkcs7": {
                "apk_bytes": _build_signed_apk([], scheme="v1", corrupt_pkcs7=True)
            },
            "unparseable_setting": {"setting_wifi": "Failure calling service settings\n"},
            "unparseable_account": {"account": "Can't find service: account\n"},
            "malformed_forward": {"forward": "malformed\n"},
            "invalid_date": {"date": "not-a-clock\n"},
            "invalid_boot_id": {"boot_id": "Error: permission denied\n"},
            "missing_alarm_state": {"alarm": "Current Alarm Manager state:\n"},
            "clock_changed_during_snapshot": {
                "alarm_sequence": [
                    _alarm_dump(),
                    _alarm_dump(
                        last_change_clock=1765526405000,
                        last_change_clock_label="2026-12-12 15:00:05.000",
                        last_change_realtime="+1h00m01s000ms",
                    ),
                ]
            },
            "adb_timeout": {"raise": subprocess.TimeoutExpired("adb", 5)},
        }

        for label, fault in bad_outputs.items():
            with self.subTest(label=label):
                base_adb = _fake_adb_responder()
                alarm_calls = [0]

                def faulty_adb(
                    endpoint, args, timeout, _fault=fault, _base=base_adb, _ac=alarm_calls
                ):
                    if endpoint == "usb-rig-1":
                        if "raise" in _fault:
                            raise _fault["raise"]
                        if (
                            args == ["shell", "pm", "list", "packages", "-3"]
                            and "shell_pm" in _fault
                        ):
                            return _fault["shell_pm"]
                        if args == ["shell", "pm", "list", "users"] and "pm_users" in _fault:
                            return _fault["pm_users"]
                        if args[:3] == ["shell", "dumpsys", "package"] and "dumpsys_pkg" in _fault:
                            return _fault["dumpsys_pkg"]
                        if args[:3] == ["shell", "pm", "path"] and "pm_path" in _fault:
                            return _fault["pm_path"]
                        if len(args) == 3 and args[0] == "pull" and "apk_bytes" in _fault:
                            Path(args[2]).write_bytes(_fault["apk_bytes"])
                            return "pulled\n"
                        if (
                            args == ["shell", "settings", "get", "global", "wifi_on"]
                            and "setting_wifi" in _fault
                        ):
                            return _fault["setting_wifi"]
                        if args == ["shell", "dumpsys", "account"] and "account" in _fault:
                            return _fault["account"]
                        if args == ["forward", "--list"] and "forward" in _fault:
                            return _fault["forward"]
                        if args == ["shell", "date", "+%s %z"] and "date" in _fault:
                            return _fault["date"]
                        if (
                            args == ["shell", "cat", "/proc/sys/kernel/random/boot_id"]
                            and "boot_id" in _fault
                        ):
                            return _fault["boot_id"]
                        if args == ["shell", "dumpsys", "alarm"]:
                            if "alarm" in _fault:
                                return _fault["alarm"]
                            if "alarm_sequence" in _fault:
                                seq = _fault["alarm_sequence"]
                                idx = _ac[0] % len(seq)
                                _ac[0] += 1
                                return seq[idx]
                    return _base(endpoint, args, timeout)

                # Case A: only rig-1 is targeted (rig-2 excluded by device_id); ticket stays queued, no grant.
                with patch.object(self.recovery, "_adb_endpoint", side_effect=faulty_adb):
                    with self.assertRaises(Refused) as caught:
                        self.take(
                            device_id="rig-1",
                            run_id=f"run-only-{label}",
                            issue_id=f"CHE-only-{label}",
                            idempotency_key=f"only-{label}",
                        )
                    self.assertEqual(caught.exception.code, "device_busy")
                    ticket = caught.exception.details["ticket"]
                    self.assertEqual(ticket["state"], "queued")
                    self.assertEqual(ticket["reserved"], [])
                    self.broker.cancel_ticket(
                        ticket_id=ticket["ticket_id"],
                        principal="agent",
                        agent_id="agent",
                        issue_id=ticket["issue_id"],
                    )

                # Case B: pool acquire where rig-1 fails snapshot and rig-2 is free -> rig-2 is granted.
                with patch.object(self.recovery, "_adb_endpoint", side_effect=faulty_adb):
                    got = self.take(
                        run_id=f"run-pool-{label}",
                        issue_id=f"CHE-pool-{label}",
                        idempotency_key=f"pool-{label}",
                    )
                self.assertEqual([d["device_id"] for d in got["devices"]], ["rig-2"])
                self.assertEqual(len(self.snapshots_in_db()), 1)
                with sqlite3.connect(self.path) as conn:
                    conn.execute(
                        "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                        (got["lease_id"],),
                    )
                    conn.execute("DELETE FROM broker_snapshots")

    def test_claim_with_failed_snapshot_does_not_grant_and_offers_next_phone_or_keeps_ticket(self):
        # Hold rig-1 and rig-2, queue a pool ticket, park it, then release both.
        with patch.object(self.recovery, "_adb_endpoint", side_effect=_fake_adb_responder()):
            self.take(run_id="h1", issue_id="CHE-h1", device_id="rig-1", idempotency_key="h1")
            self.take(run_id="h2", issue_id="CHE-h2", device_id="rig-2", idempotency_key="h2")
        with self.assertRaises(Refused) as busy:
            self.take(run_id="wait", issue_id="CHE-wait", idempotency_key="wait")
        ticket = busy.exception.details["ticket"]
        self.broker.park(
            ticket_id=ticket["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait",
            run_id="wait",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_groups SET state='released'")
        offered = self.broker.ticket_status(
            ticket_id=ticket["ticket_id"], principal="agent", agent_id="agent", issue_id="CHE-wait"
        )
        self.assertEqual(offered["state"], "offered")
        offered_dev = offered["reserved"][0]
        other_dev = "rig-2" if offered_dev == "rig-1" else "rig-1"
        offered_ep = self.broker.admitted[offered_dev]
        base_adb = _fake_adb_responder()

        def fail_offered_only(endpoint, args, timeout):
            if endpoint == offered_ep and args == ["shell", "dumpsys", "account"]:
                raise RuntimeError("adb read failed")
            return base_adb(endpoint, args, timeout)

        # Next phone (other_dev) is free -> claim refuses grant for offered_dev and offers other_dev.
        with patch.object(self.recovery, "_adb_endpoint", side_effect=fail_offered_only):
            with self.assertRaises(Refused) as caught:
                self.broker.claim(
                    ticket_id=ticket["ticket_id"],
                    principal="agent",
                    agent_id="agent",
                    issue_id="CHE-wait",
                    run_id="succ-1",
                    binding=process_identity(os.getpid()),
                    idempotency_key="claim-1",
                )
            self.assertEqual(caught.exception.code, "device_busy")
            reoffered = caught.exception.details["ticket"]
            self.assertEqual(reoffered["state"], "offered")
            self.assertEqual(reoffered["reserved"], [other_dev])

        # Single-device ticket for other_dev: snapshot failure leaves ticket queued with no grant.
        self.broker.cancel_ticket(
            ticket_id=ticket["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait",
        )
        with patch.object(self.recovery, "_adb_endpoint", side_effect=base_adb):
            hold_other = self.take(
                run_id="hold-other",
                issue_id="CHE-hold-other",
                device_id=other_dev,
                idempotency_key="hold-other",
            )
        with self.assertRaises(Refused) as busy2:
            self.take(
                run_id="wait-2",
                issue_id="CHE-wait-2",
                device_id=other_dev,
                idempotency_key="wait-2",
            )
        ticket2 = busy2.exception.details["ticket"]
        self.broker.park(
            ticket_id=ticket2["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait-2",
            run_id="wait-2",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                (hold_other["lease_id"],),
            )
        offered2 = self.broker.ticket_status(
            ticket_id=ticket2["ticket_id"],
            principal="agent",
            agent_id="agent",
            issue_id="CHE-wait-2",
        )
        self.assertEqual(offered2["state"], "offered")

        def fail_all(endpoint, args, timeout):
            raise RuntimeError("adb read failed")

        with patch.object(self.recovery, "_adb_endpoint", side_effect=fail_all):
            with self.assertRaises(Refused) as caught:
                self.broker.claim(
                    ticket_id=ticket2["ticket_id"],
                    principal="agent",
                    agent_id="agent",
                    issue_id="CHE-wait-2",
                    run_id="succ-2",
                    binding=process_identity(os.getpid()),
                    idempotency_key="claim-2",
                )
            self.assertEqual(caught.exception.code, "device_busy")
            stayed = caught.exception.details["ticket"]
            self.assertEqual(stayed["state"], "queued")
            self.assertEqual(stayed["reserved"], [])

    def test_scope_rule_excludes_avd_startup_remote_binding_and_restricted_device(self):
        # 1. Remote binding gets no snapshot and is out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for remote")
        ):
            remote_group = self.take(
                device_id="rig-1",
                binding={"mode": "remote"},
                run_id="run-remote",
                issue_id="CHE-remote",
                idempotency_key="remote",
            )
        self.assertEqual(self.snapshots_in_db(), [])
        self.assertFalse(is_autoclean_scoped(remote_group, self.registry))
        with self.assertRaises(Refused) as caught:
            self.broker.recovery(remote_group["lease_id"], "fencing", "cleaning")
        self.assertEqual(caught.exception.code, "state_conflict")

        # Release remote group cleanly to free rig-1 for subsequent checks.
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='verifying' WHERE lease_id=?",
                (remote_group["lease_id"],),
            )
        with self.assertRaises(Refused) as edge_err:
            self.broker.recovery(remote_group["lease_id"], "verifying", "released")
        self.assertEqual(edge_err.exception.code, "invalid_transition")

        # 2. Restricted device cannot be granted over raw_adb, gets no snapshot, and is out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for restricted")
        ):
            with self.assertRaises(Refused) as restricted_err:
                self.take(
                    device_id="restricted-rig",
                    run_id="run-restricted",
                    issue_id="CHE-restricted",
                    idempotency_key="restricted",
                )
            self.assertEqual(restricted_err.exception.code, "impossible_batch")
        self.assertEqual(self.snapshots_in_db(), [])
        restricted_group = {
            "lease_id": "restricted-lease",
            "pool": "rig",
            "startup": None,
            "binding": {"mode": "local"},
            "devices": [{"device_id": "restricted-rig", "restricted": True}],
            "recovery_owner": None,
        }
        self.assertFalse(is_autoclean_scoped(restricted_group, self.registry))

        # 3. Root pool is also out of scope.
        with patch.object(
            self.recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for root")
        ):
            root_group = self.take(
                pool="root",
                device_id="root-1",
                run_id="run-root",
                issue_id="CHE-root",
                idempotency_key="root",
            )
        self.assertEqual(self.snapshots_in_db(), [])
        self.assertFalse(is_autoclean_scoped(root_group, self.registry))

        # 4. AVD startup group gets no snapshot and no new edge.
        avd_registry = DeviceRegistry.load(ROOT / "tests/fixtures/device_lease/avd.json")
        avd_device = next(d for d in avd_registry.devices() if d.kind == "avd")
        avd_db = Path(self.temp.name) / "avd.db"
        avd_dir = Path(self.temp.name) / "bindings"
        avd_dir.mkdir(mode=0o700)
        from managed_runs import ManagedRuns

        binding_id = "a" * 64
        record = dict(process_identity(os.getpid()))
        record.pop("mode")
        record.update(
            version=1,
            binding_id=binding_id,
            agent_id="agent",
            principal="agent",
            task_id="run-avd",
            issue_id="CHE-avd",
            pid_namespace=os.readlink("/proc/self/ns/pid"),
        )
        record_path = avd_dir / f"{binding_id}.json"
        record_path.write_text(json.dumps(record))
        record_path.chmod(0o600)
        avd_recovery = OwnedRecovery(avd_db, registry=avd_registry)
        proof = {
            "generation": 1,
            "device": json.loads(json.dumps(asdict(avd_device))),
            "principal": "agent",
            "agent_id": "agent",
            "issue_id": "CHE-avd",
            "run_id": "run-avd",
            "grant": {"reference": "g", "observed_at": self.now, "expires_at": self.now + 900},
            "release": {
                "verifier": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                "holder": "prior",
                "evidence": "ev",
                "passed": True,
            },
        }
        avd_broker = Broker(
            avd_db,
            avd_registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            managed_runs=ManagedRuns(avd_dir),
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            startup_snapshot=lambda: proof,
            recovery_io=avd_recovery,
            recovery_owner="ops",
            ops_issue="CHE-ops",
            snapshot_io=avd_recovery.snapshot,
        )
        with patch.object(
            avd_recovery, "_adb_endpoint", side_effect=AssertionError("no snapshot for AVD")
        ):
            avd_group = avd_broker.start(
                principal="agent",
                agent_id="agent",
                issue_id="CHE-avd",
                run_id="run-avd",
                purpose="CHE-avd",
                device_id=avd_device.device_id,
                binding={"mode": "managed", "binding_id": binding_id},
                idempotency_key="start-1",
            )
        with sqlite3.connect(avd_db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM broker_snapshots").fetchone()[0], 0)
        self.assertFalse(is_autoclean_scoped(avd_group, avd_registry))
        with sqlite3.connect(avd_db) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='verifying' WHERE lease_id=?",
                (avd_group["lease_id"],),
            )
        with self.assertRaises(Refused) as avd_edge:
            avd_broker.recovery(avd_group["lease_id"], "verifying", "released")
        self.assertEqual(avd_edge.exception.code, "invalid_transition")

    def test_compose_wires_snapshot_io_to_owned_recovery(self):
        root = Path(self.temp.name) / "composed"
        root.mkdir(mode=0o700)
        (root / "locks").mkdir()
        now = time.time()
        admitted_path = root / "admitted.json"
        admitted_path.write_text(
            json.dumps(
                {
                    "generation": 1,
                    "devices": [
                        {
                            "device_id": "rig-1",
                            "endpoint": "usb-rig-1",
                            "state": "device",
                            "observed_at": now,
                            "grant": {
                                "reference": "CHE-fixture",
                                "observed_at": now,
                                "expires_at": now + 300,
                            },
                        }
                    ],
                }
            )
        )
        admitted_path.chmod(0o600)
        cfg_path = root / "composition.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "admitted": {"path": str(admitted_path), "max_age_seconds": 60},
                    "artemis_locks_dir": str(root / "locks"),
                    "android_claims": {"source": "ledger", "max_age_seconds": 60},
                    "guard_path": str(root / "claims.guard"),
                    "recovery": {
                        "adapter": "owned",
                        "owner": "ops-fixture",
                        "ops_issue": "CHE-fixture",
                    },
                    "leader_control_socket": str(root / "leader" / "control.sock"),
                    "leader_id": "5cd75ce5-d323-4004-9779-7e2ccf16bde4",
                }
            )
        )
        cfg_path.chmod(0o600)
        db_path = root / "leases.sqlite3"
        composed = compose.compose(cfg_path, self.registry, db_path=db_path)
        composed["ledger"].census(
            generation=1,
            observed_at=now,
            complete=True,
            writers=["android", "artemis"],
            claims=[],
        )
        broker = Broker(
            db_path, self.registry, clock=lambda: now, monotonic=lambda: now, **composed["broker"]
        )
        with patch.object(broker.recovery_io, "_adb_endpoint", side_effect=_fake_adb_responder()):
            group = broker.acquire(
                principal="agent",
                run_id="run-composed",
                purpose="CHE-composed",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                idempotency_key="composed-1",
            )
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT device_id, snapshot FROM broker_snapshots WHERE lease_id=?",
                (group["lease_id"],),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "rig-1")
        self.assertEqual(json.loads(rows[0][1])["account_count"], 2)


class AutocleanRunEndedTests(unittest.TestCase):
    """D2b run-ended decision and fencing wait tests (CHE-12517 / CHE-12410)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "leases.db"
        self.now = 100_000.0
        self.claim_guard = threading.RLock()
        self.registry = DeviceRegistry(
            [
                Device(
                    "rig-1", ("usb-rig-1",), pool="rig", restricted=False, identity_confirmed=True
                ),
            ]
        )
        self.bindings_dir = Path(self.temp.name) / "bindings"
        self.bindings_dir.mkdir(mode=0o700)
        self.recovery = OwnedRecovery(self.path, registry=self.registry)
        self.broker = self._make_broker()

    def _make_broker(self):
        return Broker(
            self.path,
            self.registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            managed_runs=ManagedRuns(self.bindings_dir),
            admitted={"rig-1": "usb-rig-1"},
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            recovery_io=self.recovery,
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
            snapshot_io=self.recovery.snapshot,
        )

    def _spawn_root(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
        )

        def cleanup():
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)

        self.addCleanup(cleanup)
        return proc

    def _write_managed_binding(
        self, proc, *, binding_id="b" * 64, run_id="run-1", issue_id="CHE-fixture"
    ):
        ident = dict(process_identity(proc.pid))
        ident.pop("mode")
        ident.update(
            version=1,
            binding_id=binding_id,
            agent_id="agent",
            principal="agent",
            task_id=run_id,
            issue_id=issue_id,
            pid_namespace=os.readlink("/proc/self/ns/pid"),
        )
        record_path = self.bindings_dir / f"{binding_id}.json"
        record_path.write_text(json.dumps(ident))
        record_path.chmod(0o600)
        self.addCleanup(lambda: record_path.exists() and record_path.chmod(0o600))
        return {"mode": "managed", "binding_id": binding_id}, record_path, ident

    def _acquire_rig(self, *, binding, run_id="run-1", idempotency_key="take-1"):
        with patch.object(self.recovery, "_adb_endpoint", side_effect=_fake_adb_responder()):
            return self.broker.acquire(
                principal="agent",
                agent_id="agent",
                issue_id="CHE-fixture",
                run_id=run_id,
                purpose="CHE-fixture",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                binding=binding,
                idempotency_key=idempotency_key,
            )

    def _stored_identity(self, lease_id):
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT pid, process_start, boot_id FROM broker_run_identity WHERE lease_id=?",
                (lease_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        return {"pid": row[0], "process_start": row[1], "boot_id": row[2]}

    def _audit_events(self):
        audit_path = Path(str(self.path) + ".audit.jsonl")
        if not audit_path.exists():
            return []
        return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]

    def test_1_release_while_run_root_alive_stays_fencing_and_blocks_regrant(self):
        proc = self._spawn_root()
        binding, _, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        stored = self._stored_identity(group["lease_id"])
        self.assertEqual(stored["pid"], proc.pid)

        released = self.broker.release(
            lease_id=group["lease_id"], principal="agent", run_id="run-1"
        )
        self.assertEqual(released["state"], "fencing")

        with patch.object(
            self.recovery, "fence", side_effect=AssertionError("must wait while root alive")
        ):
            self.broker.maintain()

        status = self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.assertEqual(status["state"], "fencing")

        proc2 = self._spawn_root()
        binding2, _, _ = self._write_managed_binding(
            proc2, binding_id="c" * 64, run_id="run-2", issue_id="CHE-other"
        )
        with patch.object(self.recovery, "_adb_endpoint", side_effect=_fake_adb_responder()):
            with self.assertRaises(Refused) as caught:
                self.broker.acquire(
                    principal="agent",
                    agent_id="agent",
                    issue_id="CHE-other",
                    run_id="run-2",
                    purpose="CHE-other",
                    pool="rig",
                    device_id="rig-1",
                    ttl=300,
                    binding=binding2,
                    idempotency_key="take-2",
                )
        self.assertEqual(caught.exception.code, "device_busy")

    def test_2_live_run_root_with_deleted_binding_record_stays_fencing(self):
        proc = self._spawn_root()
        binding, record_path, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        record_path.unlink()

        with (
            patch.object(
                self.broker.managed_runs,
                "alive",
                side_effect=AssertionError("fencing decision must not read binding file"),
            ),
            patch.object(
                self.recovery, "fence", side_effect=AssertionError("must wait while root alive")
            ),
        ):
            self.broker.maintain()

        status = self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.assertEqual(status["state"], "fencing")

    def test_3_live_run_root_with_unreadable_binding_record_stays_fencing(self):
        proc = self._spawn_root()
        binding, record_path, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        record_path.chmod(0o000)

        with patch.object(
            self.recovery, "fence", side_effect=AssertionError("must wait while root alive")
        ):
            self.broker.maintain()

        status = self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.assertEqual(status["state"], "fencing")

    def test_4_proc_read_or_parse_error_is_unknown_and_quarantines_15m_after_expiry(self):
        proc = self._spawn_root()
        binding, _, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        stored = self._stored_identity(group["lease_id"])
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")

        orig_read_text = Path.read_text
        stat_path = Path(f"/proc/{proc.pid}/stat")
        boot_path = Path("/proc/sys/kernel/random/boot_id")

        # Direct classification checks for permission error, parse error, unreadable boot_id.
        def perm_read(path_self, *args, **kwargs):
            if path_self == stat_path:
                raise PermissionError(13, "permission denied")
            return orig_read_text(path_self, *args, **kwargs)

        def parse_read(path_self, *args, **kwargs):
            if path_self == stat_path:
                return f"{proc.pid} (python) S broken"
            return orig_read_text(path_self, *args, **kwargs)

        def boot_err_read(path_self, *args, **kwargs):
            if path_self == boot_path:
                raise PermissionError(13, "boot_id denied")
            return orig_read_text(path_self, *args, **kwargs)

        with patch.object(Path, "read_text", perm_read):
            self.assertEqual(broker_mod.run_root_liveness(stored), "unknown")
        with patch.object(Path, "read_text", parse_read):
            self.assertEqual(broker_mod.run_root_liveness(stored), "unknown")
        with patch.object(Path, "read_text", boot_err_read):
            self.assertEqual(broker_mod.run_root_liveness(stored), "unknown")

        # Stays fencing before expiry + 15 min when /proc/<pid>/stat fails, then quarantines.
        with patch.object(Path, "read_text", perm_read):
            self.broker.maintain()
            self.assertEqual(
                self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                    "state"
                ],
                "fencing",
            )
            self.now = group["expires_at"] + 899
            self.broker.maintain()
            self.assertEqual(
                self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                    "state"
                ],
                "fencing",
            )
            self.now = group["expires_at"] + 900
            self.broker.maintain()

        quarantined = self.broker.status(
            lease_id=group["lease_id"], principal="agent", run_id="run-1"
        )
        self.assertEqual(quarantined["state"], "quarantine")
        self.assertEqual(quarantined["check_name"], "quiescence")
        self.assertEqual(quarantined["recovery_owner"], "ops-fixture")
        self.assertEqual(quarantined["ops_issue"], "CHE-fixture")

        # Parse error also triggers quarantine 15 min after expiry with check_name=quiescence.
        proc2 = self._spawn_root()
        binding2, _, _ = self._write_managed_binding(proc2, binding_id="d" * 64, run_id="run-2")
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_groups SET state='released'")
        group2 = self._acquire_rig(binding=binding2, run_id="run-2", idempotency_key="take-2")
        self.broker.release(lease_id=group2["lease_id"], principal="agent", run_id="run-2")
        stat_path2 = Path(f"/proc/{proc2.pid}/stat")

        def parse_read2(path_self, *args, **kwargs):
            if path_self == stat_path2:
                return "unparseable-no-parens"
            return orig_read_text(path_self, *args, **kwargs)

        with patch.object(Path, "read_text", parse_read2):
            self.now = group2["expires_at"] + 900
            self.broker.maintain()
        q2 = self.broker.status(lease_id=group2["lease_id"], principal="agent", run_id="run-2")
        self.assertEqual(q2["state"], "quarantine")
        self.assertEqual(q2["check_name"], "quiescence")

    def test_5_pid_reuse_zombie_missing_and_boot_id_change_return_ended(self):
        proc = self._spawn_root()
        binding, _, ident = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        stored = self._stored_identity(group["lease_id"])
        self.assertEqual(broker_mod.run_root_liveness(stored), "alive")

        # Root exits and a new process reuses the same PID with a different start time.
        proc.stdin.close()
        proc.wait(timeout=5)
        self.assertEqual(broker_mod.run_root_liveness(stored), "ended")

        fake_proc = Path(self.temp.name) / "fake_proc"
        (fake_proc / "sys/kernel/random").mkdir(parents=True)
        (fake_proc / "sys/kernel/random/boot_id").write_text(stored["boot_id"] + "\n")
        (fake_proc / str(stored["pid"])).mkdir(parents=True)
        new_start = str(int(stored["process_start"]) + 100)
        stat_fields = ["1"] * 18 + [new_start]
        (fake_proc / str(stored["pid"]) / "stat").write_text(
            f"{stored['pid']} (other) S " + " ".join(stat_fields)
        )
        self.assertEqual(broker_mod.run_root_liveness(stored, proc_dir=fake_proc), "ended")

        # Zombie process with same start time also returns ended.
        same_fields = ["1"] * 18 + [stored["process_start"]]
        (fake_proc / str(stored["pid"]) / "stat").write_text(
            f"{stored['pid']} (python) Z " + " ".join(same_fields)
        )
        self.assertEqual(broker_mod.run_root_liveness(stored, proc_dir=fake_proc), "ended")

        # Different boot_id returns ended.
        (fake_proc / str(stored["pid"]) / "stat").write_text(
            f"{stored['pid']} (python) S " + " ".join(same_fields)
        )
        (fake_proc / "sys/kernel/random/boot_id").write_text("different-boot-id\n")
        self.assertEqual(broker_mod.run_root_liveness(stored, proc_dir=fake_proc), "ended")

        # Same boot_id and same start_time returns alive.
        (fake_proc / "sys/kernel/random/boot_id").write_text(stored["boot_id"] + "\n")
        self.assertEqual(broker_mod.run_root_liveness(stored, proc_dir=fake_proc), "alive")

        # End-to-end: broker.maintain() sees PID reuse as ended and advances past quiescence wait.
        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.broker.proc_dir = fake_proc
        (fake_proc / str(stored["pid"]) / "stat").write_text(
            f"{stored['pid']} (other) S " + " ".join(stat_fields)
        )

        def fence_ok(grp, *, timeout):
            self.assertGreater(timeout, 0)
            self.recovery._fenced.add(grp["lease_id"])
            return True

        with (
            patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence,
            patch.object(self.recovery, "clean_snapshot", return_value=True),
        ):
            self.broker.maintain()
        mocked_fence.assert_called_once()
        self.assertEqual(
            self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "verifying",
        )

    def test_6_broker_restart_while_fencing_waits_on_same_stored_identity(self):
        proc = self._spawn_root()
        binding, record_path, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)
        stored_before = self._stored_identity(group["lease_id"])

        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.broker.maintain()
        self.assertEqual(
            self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "fencing",
        )
        record_path.unlink()

        # Simulate broker restart with a fresh Broker + OwnedRecovery instance.
        self.recovery = OwnedRecovery(self.path, registry=self.registry)
        restarted = self._make_broker()
        restarted.restart()
        with patch.object(
            self.recovery, "fence", side_effect=AssertionError("must wait after restart")
        ):
            restarted.maintain()

        self.assertEqual(self._stored_identity(group["lease_id"]), stored_before)
        self.assertEqual(
            restarted.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "fencing",
        )

        # Once the root exits after restart, fencing proceeds and finishes reconcile.
        proc.stdin.close()
        proc.wait(timeout=5)

        def fence_ok(grp, *, timeout):
            self.assertGreater(timeout, 0)
            self.recovery._fenced.add(grp["lease_id"])
            return True

        with (
            patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence,
            patch.object(self.recovery, "clean_snapshot", return_value=True),
        ):
            restarted.maintain()
        mocked_fence.assert_called_once()
        self.assertEqual(
            restarted.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "verifying",
        )
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM broker_reconcile").fetchone()[0], 0)

    def test_7_ttl_expiry_with_run_alive_quarantines_15_min_later_if_not_ended(self):
        proc = self._spawn_root()
        binding, _, _ = self._write_managed_binding(proc)
        group = self._acquire_rig(binding=binding)

        # TTL expires while root is still alive -> moves active -> fencing and waits.
        self.now = group["expires_at"]
        with patch.object(
            self.recovery, "fence", side_effect=AssertionError("must wait while root alive")
        ):
            self.broker.maintain()
        self.assertEqual(
            self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "fencing",
        )

        # 14m59s after expiry: still alive -> still fencing.
        self.now = group["expires_at"] + 899
        with patch.object(
            self.recovery, "fence", side_effect=AssertionError("must wait before 15m")
        ):
            self.broker.maintain()
        self.assertEqual(
            self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")[
                "state"
            ],
            "fencing",
        )

        # 15m after expiry with run still alive -> quarantine with check_name quiescence.
        self.now = group["expires_at"] + 900
        self.broker.maintain()
        status = self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-1")
        self.assertEqual(status["state"], "quarantine")
        self.assertEqual(status["check_name"], "quiescence")

        # Contrast: if the run ends by 15m after expiry, it proceeds instead of quarantining.
        proc2 = self._spawn_root()
        binding2, _, _ = self._write_managed_binding(proc2, binding_id="e" * 64, run_id="run-2")
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE broker_groups SET state='released'")
        group2 = self._acquire_rig(binding=binding2, run_id="run-2", idempotency_key="take-2")
        self.now = group2["expires_at"]
        self.broker.maintain()
        self.assertEqual(
            self.broker.status(lease_id=group2["lease_id"], principal="agent", run_id="run-2")[
                "state"
            ],
            "fencing",
        )
        proc2.stdin.close()
        proc2.wait(timeout=5)
        self.now = group2["expires_at"] + 900

        def fence_ok(grp, *, timeout):
            self.assertGreater(timeout, 0)
            self.recovery._fenced.add(grp["lease_id"])
            return True

        with (
            patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence,
            patch.object(self.recovery, "clean_snapshot", return_value=True),
        ):
            self.broker.maintain()
        mocked_fence.assert_called_once()
        self.assertEqual(
            self.broker.status(lease_id=group2["lease_id"], principal="agent", run_id="run-2")[
                "state"
            ],
            "verifying",
        )

    def test_8_registry_change_after_grant_keeps_fencing_without_signal_or_regrant(self):
        cases = (
            (
                "reclassified_pool",
                DeviceRegistry(
                    [
                        Device(
                            "rig-1",
                            ("usb-rig-1",),
                            pool="root",
                            restricted=False,
                            identity_confirmed=True,
                        )
                    ]
                ),
                "root",
                "device_busy",
            ),
            (
                "restricted",
                DeviceRegistry(
                    [
                        Device(
                            "rig-1",
                            ("usb-rig-1",),
                            pool="rig",
                            restricted=True,
                            identity_confirmed=True,
                            restricted_policy="che-2129",
                        )
                    ]
                ),
                "rig",
                "impossible_batch",
            ),
            ("removed", DeviceRegistry([]), "rig", "impossible_batch"),
        )
        for idx, (label, new_registry, regrant_pool, expected_refusal) in enumerate(cases):
            with self.subTest(case=label):
                if idx > 0:
                    with sqlite3.connect(self.path) as conn:
                        conn.execute("UPDATE broker_groups SET state='released'")
                self.broker.registry = DeviceRegistry(
                    [
                        Device(
                            "rig-1",
                            ("usb-rig-1",),
                            pool="rig",
                            restricted=False,
                            identity_confirmed=True,
                        )
                    ]
                )
                self.recovery.registry = self.broker.registry
                proc = self._spawn_root()
                binding, _, _ = self._write_managed_binding(
                    proc, binding_id=f"{idx + 1}" * 64, run_id=f"run-reg-{idx}"
                )
                group = self._acquire_rig(
                    binding=binding, run_id=f"run-reg-{idx}", idempotency_key=f"take-reg-{idx}"
                )

                # Mutate registry after grant before release/maintain.
                self.broker.registry = new_registry
                self.recovery.registry = new_registry

                self.broker.release(
                    lease_id=group["lease_id"], principal="agent", run_id=f"run-reg-{idx}"
                )
                with patch.object(
                    self.recovery,
                    "_stop",
                    side_effect=AssertionError("must not signal live root"),
                ):
                    self.broker.maintain()

                self.assertIsNone(proc.poll())
                status = self.broker.status(
                    lease_id=group["lease_id"], principal="agent", run_id=f"run-reg-{idx}"
                )
                self.assertEqual(status["state"], "fencing")

                proc2 = self._spawn_root()
                binding2, _, _ = self._write_managed_binding(
                    proc2,
                    binding_id=f"{idx + 4}" * 64,
                    run_id=f"run-regrant-{idx}",
                    issue_id=f"CHE-other-{idx}",
                )
                with patch.object(
                    self.recovery, "_adb_endpoint", side_effect=_fake_adb_responder()
                ):
                    with self.assertRaises(Refused) as caught:
                        self.broker.acquire(
                            principal="agent",
                            agent_id="agent",
                            issue_id=f"CHE-other-{idx}",
                            run_id=f"run-regrant-{idx}",
                            purpose=f"CHE-other-{idx}",
                            pool=regrant_pool,
                            device_id="rig-1",
                            ttl=300,
                            binding=binding2,
                            idempotency_key=f"regrant-{idx}",
                        )
                self.assertEqual(caught.exception.code, expected_refusal)

                # Still alive at expiry + 15 min -> quarantines with quiescence, never signals root.
                self.now = group["expires_at"] + 900
                with patch.object(
                    self.recovery,
                    "_stop",
                    side_effect=AssertionError("must not signal live root on quiescence timeout"),
                ):
                    self.broker.maintain()
                self.assertIsNone(proc.poll())
                q = self.broker.status(
                    lease_id=group["lease_id"], principal="agent", run_id=f"run-reg-{idx}"
                )
                self.assertEqual(q["state"], "quarantine")
                self.assertEqual(q["check_name"], "quiescence")

    def test_9_missing_snapshot_row_keeps_fencing_without_signaling_live_root(self):
        proc = self._spawn_root()
        binding, _, _ = self._write_managed_binding(proc, binding_id="f" * 64, run_id="run-nosnap")
        group = self._acquire_rig(
            binding=binding, run_id="run-nosnap", idempotency_key="take-nosnap"
        )

        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM broker_snapshots WHERE lease_id=?", (group["lease_id"],))

        self.broker.release(lease_id=group["lease_id"], principal="agent", run_id="run-nosnap")
        with (
            patch.object(
                self.recovery,
                "_stop",
                side_effect=AssertionError("must not signal live root"),
            ),
            patch.object(
                self.recovery,
                "fence",
                side_effect=AssertionError("must wait while root alive even without snapshot"),
            ),
        ):
            self.broker.maintain()

        self.assertIsNone(proc.poll())
        status = self.broker.status(
            lease_id=group["lease_id"], principal="agent", run_id="run-nosnap"
        )
        self.assertEqual(status["state"], "fencing")

        with sqlite3.connect(self.path) as conn:
            step = conn.execute(
                "SELECT step, result FROM broker_fence_steps WHERE lease_id=? ORDER BY seq DESC LIMIT 1",
                (group["lease_id"],),
            ).fetchone()
        self.assertEqual(step, ("run_ended", "alive"))

        self.now = group["expires_at"] + 900
        with patch.object(
            self.recovery,
            "_stop",
            side_effect=AssertionError("must not signal live root on quiescence timeout"),
        ):
            self.broker.maintain()
        self.assertIsNone(proc.poll())
        q = self.broker.status(lease_id=group["lease_id"], principal="agent", run_id="run-nosnap")
        self.assertEqual(q["state"], "quarantine")
        self.assertEqual(q["check_name"], "quiescence")


class AutocleanCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "leases.db"
        self.ict = timezone(timedelta(hours=7))
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        self.claim_guard = threading.RLock()
        self.registry = DeviceRegistry(
            [
                Device(
                    "rig-1", ("usb-rig-1",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device(
                    "rig-2", ("usb-rig-2",), pool="rig", restricted=False, identity_confirmed=True
                ),
                Device("root-1", pool="root", restricted=False, identity_confirmed=True),
            ]
        )
        self.recovery = OwnedRecovery(
            self.path, registry=self.registry, monotonic=lambda: self.now, clock=lambda: self.now
        )
        self.broker = Broker(
            self.path,
            self.registry,
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            admitted={"rig-1": "usb-rig-1", "rig-2": "usb-rig-2", "root-1": "root-1"},
            admission_sources={"artemis": lambda: [], "android": lambda: []},
            admission_guard=lambda: self.claim_guard,
            recovery_io=self.recovery,
            recovery_owner="ops-fixture",
            ops_issue="CHE-fixture",
            snapshot_io=self.recovery.snapshot,
        )

    def worker(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

        self.addCleanup(cleanup)
        return proc, process_identity(proc.pid)

    def acquire_with_snapshot(
        self,
        *,
        device_id="rig-1",
        count=1,
        pool="rig",
        binding=None,
        packages=None,
        dumpsys_packages=None,
        settings=None,
        date_output=None,
        boot_id="boot-rig-1",
        alarm_output=None,
        run_id="run-1",
        idempotency_key="take-1",
    ):
        if binding is None:
            proc, binding = self.worker()
        else:
            proc = None
        if date_output is None:
            date_output = f"{int(self.now)} +0700"
        adb = _fake_adb_responder(
            packages=packages,
            dumpsys_packages=dumpsys_packages,
            settings=settings,
            date_output=date_output,
            boot_id=boot_id,
            alarm_output=alarm_output,
        )
        with patch.object(self.recovery, "_adb_endpoint", side_effect=adb):
            group = self.broker.acquire(
                principal="agent",
                run_id=run_id,
                purpose="CHE-12520",
                pool=pool,
                device_id=device_id,
                count=count,
                ttl=300,
                binding=binding,
                idempotency_key=idempotency_key,
            )
        return group, proc

    def release_and_maintain(self, group, *, adb_side_effect, worker=None):
        scoped = broker_mod.is_autoclean_scoped(group, self.registry)

        def fence_scoped(grp, *, timeout):
            self.recovery._fenced.add(grp["lease_id"])
            return True

        fence_ctx = (
            patch.object(self.recovery, "fence", side_effect=fence_scoped)
            if scoped
            else patch.object(self.recovery, "_daemon_pid", return_value=os.getpid())
        )
        with (
            fence_ctx,
            patch.object(self.recovery, "_daemon_pid", return_value=os.getpid()),
            patch.object(self.recovery, "_adb_endpoint", side_effect=adb_side_effect),
        ):
            self.broker.release(
                lease_id=group["lease_id"], principal="agent", run_id=group["run_id"]
            )
            if worker is not None and scoped:
                worker.terminate()
                worker.wait(timeout=5)
            self.broker.maintain()
        if worker is not None:
            worker.wait(timeout=5)
        with sqlite3.connect(self.path) as conn:
            return conn.execute(
                "SELECT state FROM broker_groups WHERE lease_id=?", (group["lease_id"],)
            ).fetchone()[0]

    def _mutable_adb(
        self,
        *,
        packages,
        dumpsys_packages,
        settings,
        tz="+0700",
        device_epoch=None,
        boot_id="boot-rig-1",
        alarm_output=None,
        calls=None,
        uninstall_result="Success",
    ):
        if alarm_output is None:
            alarm_output = _alarm_dump()

        def adb(endpoint, args, timeout):
            if calls is not None:
                calls.append((endpoint, list(args)))
            if args == ["forward", "--list"] or args == ["reverse", "--list"]:
                return "\n"
            if args == ["shell", "pm", "list", "packages", "-3"]:
                return "".join(f"package:{pkg}\n" for pkg in packages)
            if args[:4] == ["shell", "pm", "list", "packages"] and len(args) == 5:
                pkg = args[4]
                return f"package:{pkg}\n" if pkg in packages else ""
            if args == ["shell", "date", "+%z"]:
                return tz + "\n"
            if args == ["shell", "date", "+%s %z"]:
                epoch = int(self.now) if device_epoch is None else device_epoch
                return f"{epoch} {tz}\n"
            if args == ["shell", "cat", "/proc/sys/kernel/random/boot_id"]:
                return boot_id + "\n"
            if args == ["shell", "dumpsys", "alarm"]:
                return alarm_output
            if args[:3] == ["shell", "dumpsys", "package"] and len(args) == 4:
                return dumpsys_packages[args[3]]
            if args[:3] == ["shell", "settings", "get"] and len(args) == 5:
                return settings.get((args[3], args[4]), "null") + "\n"
            if args[:3] == ["shell", "settings", "put"] and len(args) == 6:
                settings[(args[3], args[4])] = args[5]
                return ""
            if args[:3] == ["shell", "settings", "delete"] and len(args) == 5:
                settings[(args[3], args[4])] = "null"
                return ""
            if len(args) == 2 and args[0] == "uninstall":
                if uninstall_result == "Success":
                    packages[:] = [p for p in packages if p != args[1]]
                return uninstall_result + "\n"
            raise AssertionError(f"unexpected adb args: {args}")

        return adb

    def test_package_installed_during_lease_is_uninstalled(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp() + 0.5
        group, worker = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={
                "com.example.app": _dumpsys_package(
                    "com.example.app",
                    first_install="2026-12-10 08:00:00",
                    last_update="2026-12-11 09:30:00",
                )
            },
        )
        self.now += 120
        current_packages = ["com.example.app", "com.example.newapp", "com.example.next_sec"]
        dumpsys_map = {
            "com.example.app": _dumpsys_package(
                "com.example.app",
                first_install="2026-12-10 08:00:00",
                last_update="2026-12-11 09:30:00",
            ),
            "com.example.newapp": _dumpsys_package(
                "com.example.newapp",
                first_install="2026-12-12 15:02:00",
                last_update="2026-12-12 15:02:00",
            ),
            "com.example.next_sec": _dumpsys_package(
                "com.example.next_sec",
                first_install="2026-12-12 15:00:01",
                last_update="2026-12-12 15:00:01",
            ),
        }
        settings = {
            ("global", "stay_on_while_plugged_in"): "3",
            ("system", "screen_brightness"): "128",
        }
        calls = []
        adb = self._mutable_adb(
            packages=current_packages,
            dumpsys_packages=dumpsys_map,
            settings=settings,
            calls=calls,
        )
        lock_free = []

        def checked_adb(endpoint, args, timeout):
            if args == ["uninstall", "com.example.newapp"]:
                with sqlite3.connect(self.path, timeout=0) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    lock_free.append(True)
            return adb(endpoint, args, timeout)

        state = self.release_and_maintain(group, adb_side_effect=checked_adb, worker=worker)
        self.assertEqual(state, "verifying")
        self.assertTrue(lock_free)
        self.assertEqual(current_packages, ["com.example.app"])
        uninstalled = [c[1][1] for c in calls if c[1][0] == "uninstall"]
        self.assertEqual(sorted(uninstalled), ["com.example.newapp", "com.example.next_sec"])

    def test_same_second_and_clock_uncertainty_quarantine_without_uninstall(self):
        grant_dt = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict)
        grant_epoch = int(grant_dt.timestamp())

        # 1. Same-second gap: grant at 15:00:00.500, omitted package displays 15:00:00 -> quarantine.
        self.now = grant_epoch + 0.5
        group_same, worker_same = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            run_id="run-same-sec",
            idempotency_key="same-sec",
        )
        self.now += 30
        pkgs_same = ["com.example.app", "com.example.ambiguous"]
        calls_same = []
        adb_same = self._mutable_adb(
            packages=pkgs_same,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.ambiguous": _dumpsys_package(
                    "com.example.ambiguous",
                    first_install="2026-12-12 15:00:00",
                    last_update="2026-12-12 15:00:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            calls=calls_same,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(group_same, adb_side_effect=adb_same, worker=worker_same),
                "quarantine",
            )
            self.assertIn("com.example.ambiguous", pkgs_same)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_same))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_same["lease_id"],),
                )

        # 2. Device clock ahead of host at grant: omitted package before device grant epoch -> quarantine,
        #    even though its timestamp is after host grant time.
        self.now = grant_epoch
        skewed_grant_epoch = grant_epoch + 600  # device clock is 15:10:00 while host is 15:00:00
        group_skew, worker_skew = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{skewed_grant_epoch} +0700",
            run_id="run-skew",
            idempotency_key="skew",
        )
        self.now += 60
        pkgs_skew = ["com.example.app", "com.example.pregrant_skew"]
        calls_skew = []
        adb_skew = self._mutable_adb(
            packages=pkgs_skew,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.pregrant_skew": _dumpsys_package(
                    "com.example.pregrant_skew",
                    first_install="2026-12-12 15:05:00",
                    last_update="2026-12-12 15:05:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=skewed_grant_epoch + 60,
            calls=calls_skew,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(group_skew, adb_side_effect=adb_skew, worker=worker_skew),
                "quarantine",
            )
            self.assertIn("com.example.pregrant_skew", pkgs_skew)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_skew))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_skew["lease_id"],),
                )

        # 3. Device clock drift/jump during lease -> quarantine without uninstall.
        self.now = grant_epoch
        group_drift, worker_drift = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            run_id="run-drift",
            idempotency_key="drift",
        )
        self.now += 120
        pkgs_drift = ["com.example.app", "com.example.after"]
        calls_drift = []
        adb_drift = self._mutable_adb(
            packages=pkgs_drift,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.after": _dumpsys_package(
                    "com.example.after",
                    first_install="2026-12-12 15:02:00",
                    last_update="2026-12-12 15:02:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=grant_epoch + 30,  # host elapsed 120s, device elapsed 30s
            calls=calls_drift,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_drift, adb_side_effect=adb_drift, worker=worker_drift
                ),
                "quarantine",
            )
            self.assertIn("com.example.after", pkgs_drift)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_drift))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_drift["lease_id"],),
                )

        # 4. Timezone change during lease (+0700 -> +0000) -> quarantine without uninstall.
        self.now = grant_epoch
        group_tz, worker_tz = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            run_id="run-tz-change",
            idempotency_key="tz-change",
        )
        self.now += 60
        pkgs_tz = ["com.example.app", "com.example.tz"]
        calls_tz = []
        adb_tz = self._mutable_adb(
            packages=pkgs_tz,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.tz": _dumpsys_package(
                    "com.example.tz",
                    first_install="2026-12-12 15:01:00",
                    last_update="2026-12-12 15:01:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            tz="+0000",
            calls=calls_tz,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(group_tz, adb_side_effect=adb_tz, worker=worker_tz),
                "quarantine",
            )
            self.assertIn("com.example.tz", pkgs_tz)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_tz))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_tz["lease_id"],),
                )

        # 5. Missing grant clock basis row -> quarantine without uninstall.
        self.now = grant_epoch
        group_noclock, worker_noclock = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            run_id="run-no-clock",
            idempotency_key="no-clock",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "DELETE FROM broker_snapshot_clocks WHERE lease_id=?",
                (group_noclock["lease_id"],),
            )
        self.now += 60
        pkgs_noclock = ["com.example.app", "com.example.noclock"]
        calls_noclock = []
        adb_noclock = self._mutable_adb(
            packages=pkgs_noclock,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.noclock": _dumpsys_package(
                    "com.example.noclock",
                    first_install="2026-12-12 15:01:00",
                    last_update="2026-12-12 15:01:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            calls=calls_noclock,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_noclock, adb_side_effect=adb_noclock, worker=worker_noclock
                ),
                "quarantine",
            )
            self.assertIn("com.example.noclock", pkgs_noclock)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_noclock))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_noclock["lease_id"],),
                )

        # 6. Steady skewed device clock (+600s ahead of host) uninstalls a genuinely post-grant package.
        self.now = grant_epoch
        group_steady_skew, worker_steady_skew = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{skewed_grant_epoch} +0700",
            run_id="run-steady-skew",
            idempotency_key="steady-skew",
        )
        self.now += 120
        pkgs_steady_skew = ["com.example.app", "com.example.postgrant_skew"]
        calls_steady_skew = []
        adb_steady_skew = self._mutable_adb(
            packages=pkgs_steady_skew,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.postgrant_skew": _dumpsys_package(
                    "com.example.postgrant_skew",
                    first_install="2026-12-12 15:11:00",
                    last_update="2026-12-12 15:11:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=skewed_grant_epoch + 120,
            calls=calls_steady_skew,
        )
        self.assertEqual(
            self.release_and_maintain(
                group_steady_skew, adb_side_effect=adb_steady_skew, worker=worker_steady_skew
            ),
            "verifying",
        )
        self.assertEqual(pkgs_steady_skew, ["com.example.app"])
        self.assertEqual(
            [c[1][1] for c in calls_steady_skew if c[1][0] == "uninstall"],
            ["com.example.postgrant_skew"],
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                (group_steady_skew["lease_id"],),
            )

        # 7. Delayed grant after clock sample: sample at 15:00:00, omitted package installed
        #    at 15:00:02, grant commits at 15:00:03 -> must quarantine without uninstalling.
        self.now = grant_epoch
        base_delay_adb = _fake_adb_responder(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
        )

        def delayed_grant_adb(endpoint, args, timeout):
            out = base_delay_adb(endpoint, args, timeout)
            if args == ["shell", "date", "+%s %z"]:
                # Simulate a 3 s delay between the device clock sample and the actual grant.
                self.now += 3
            return out

        proc_delay, binding_delay = self.worker()
        with patch.object(self.recovery, "_adb_endpoint", side_effect=delayed_grant_adb):
            group_delay = self.broker.acquire(
                principal="agent",
                run_id="run-delayed-grant",
                purpose="CHE-12520",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                binding=binding_delay,
                idempotency_key="delayed-grant",
            )
        self.assertEqual(group_delay["started_at"], grant_epoch + 3)
        self.now += 60  # 15:01:03
        pkgs_delay = ["com.example.app", "com.example.pregrant_interval"]
        calls_delay = []
        adb_delay = self._mutable_adb(
            packages=pkgs_delay,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.pregrant_interval": _dumpsys_package(
                    "com.example.pregrant_interval",
                    first_install="2026-12-12 15:00:02",
                    last_update="2026-12-12 15:00:02",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=grant_epoch + 63,
            calls=calls_delay,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_delay, adb_side_effect=adb_delay, worker=proc_delay
                ),
                "quarantine",
            )
            self.assertIn("com.example.pregrant_interval", pkgs_delay)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_delay))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_delay["lease_id"],),
                )

        # 8. Delayed grant (sample 15:00:00, grant 15:00:03) DOES uninstall a package installed
        #    strictly after the grant bound (15:00:04 > 15:00:03).
        self.now = grant_epoch
        proc_delay_ok, binding_delay_ok = self.worker()
        with patch.object(self.recovery, "_adb_endpoint", side_effect=delayed_grant_adb):
            group_delay_ok = self.broker.acquire(
                principal="agent",
                run_id="run-delayed-grant-ok",
                purpose="CHE-12520",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                binding=binding_delay_ok,
                idempotency_key="delayed-grant-ok",
            )
        self.now += 60  # 15:01:03
        pkgs_delay_ok = ["com.example.app", "com.example.postgrant_after_delay"]
        calls_delay_ok = []
        adb_delay_ok = self._mutable_adb(
            packages=pkgs_delay_ok,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.postgrant_after_delay": _dumpsys_package(
                    "com.example.postgrant_after_delay",
                    first_install="2026-12-12 15:00:04",
                    last_update="2026-12-12 15:00:04",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=grant_epoch + 63,
            calls=calls_delay_ok,
        )
        self.assertEqual(
            self.release_and_maintain(
                group_delay_ok, adb_side_effect=adb_delay_ok, worker=proc_delay_ok
            ),
            "verifying",
        )
        self.assertEqual(pkgs_delay_ok, ["com.example.app"])
        self.assertEqual(
            [c[1][1] for c in calls_delay_ok if c[1][0] == "uninstall"],
            ["com.example.postgrant_after_delay"],
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                (group_delay_ok["lease_id"],),
            )

        # 9. Forward-and-back clock change between sample and cleanup (net drift = 0):
        #    sample at 15:00:00 -> clock +10s -> pre-grant install at real 15:00:02 (15:00:12)
        #    -> grant at real 15:00:03 -> clock -10s before cleanup -> must quarantine without uninstalling.
        self.now = grant_epoch
        base_fb_adb = _fake_adb_responder(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
        )

        def forward_back_grant_adb(endpoint, args, timeout):
            out = base_fb_adb(endpoint, args, timeout)
            if args == ["shell", "date", "+%s %z"]:
                self.now += 3
            return out

        proc_fb, binding_fb = self.worker()
        with patch.object(self.recovery, "_adb_endpoint", side_effect=forward_back_grant_adb):
            group_fb = self.broker.acquire(
                principal="agent",
                run_id="run-forward-back",
                purpose="CHE-12520",
                pool="rig",
                device_id="rig-1",
                ttl=300,
                binding=binding_fb,
                idempotency_key="forward-back",
            )
        self.now += 60  # 15:01:03
        pkgs_fb = ["com.example.app", "com.example.forward_back_gap"]
        calls_fb = []
        adb_fb = self._mutable_adb(
            packages=pkgs_fb,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.forward_back_gap": _dumpsys_package(
                    "com.example.forward_back_gap",
                    first_install="2026-12-12 15:00:12",
                    last_update="2026-12-12 15:00:12",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            device_epoch=grant_epoch + 63,
            alarm_output=_alarm_dump(
                last_change_clock=(grant_epoch + 30) * 1000,
                last_change_clock_label="2026-12-12 15:00:30.000",
                last_change_realtime="+1h00m30s000ms",
            ),
            calls=calls_fb,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(group_fb, adb_side_effect=adb_fb, worker=proc_fb),
                "quarantine",
            )
            self.assertIn("com.example.forward_back_gap", pkgs_fb)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_fb))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_fb["lease_id"],),
                )

        # 10. Reboot between grant and cleanup (boot_id changed, alarm reset to 0) -> quarantine.
        self.now = grant_epoch
        group_reboot, worker_reboot = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            boot_id="boot-1",
            run_id="run-reboot",
            idempotency_key="reboot",
        )
        self.now += 60
        pkgs_reboot = ["com.example.app", "com.example.after_reboot"]
        calls_reboot = []
        adb_reboot = self._mutable_adb(
            packages=pkgs_reboot,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.after_reboot": _dumpsys_package(
                    "com.example.after_reboot",
                    first_install="2026-12-12 15:01:00",
                    last_update="2026-12-12 15:01:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            boot_id="boot-2",
            calls=calls_reboot,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_reboot, adb_side_effect=adb_reboot, worker=worker_reboot
                ),
                "quarantine",
            )
            self.assertIn("com.example.after_reboot", pkgs_reboot)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_reboot))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_reboot["lease_id"],),
                )

        # 11. Clock correction before snapshot (install at real 14:59 with clock at 16:00,
        #     corrected before 15:00 grant) -> must quarantine without uninstalling.
        self.now = grant_epoch
        prior_alarm = _alarm_dump(
            last_change_clock=(grant_epoch - 30) * 1000,
            last_change_clock_label="2026-12-12 14:59:30.000",
            last_change_realtime="+12s345ms",
        )
        group_prior, worker_prior = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            alarm_output=prior_alarm,
            run_id="run-prior-change",
            idempotency_key="prior-change",
        )
        self.now += 60
        pkgs_prior = ["com.example.app", "com.example.pre_future_gap"]
        calls_prior = []
        adb_prior = self._mutable_adb(
            packages=pkgs_prior,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.pre_future_gap": _dumpsys_package(
                    "com.example.pre_future_gap",
                    first_install="2026-12-12 16:00:00",
                    last_update="2026-12-12 16:00:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            alarm_output=prior_alarm,
            calls=calls_prior,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_prior, adb_side_effect=adb_prior, worker=worker_prior
                ),
                "quarantine",
            )
            self.assertIn("com.example.pre_future_gap", pkgs_prior)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_prior))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_prior["lease_id"],),
                )

        # 12. Same prior clock correction with cleanup AFTER 16:00 (so install_ts <= clean_epoch)
        #     still quarantines because pre-snapshot clock correction makes ordering uncertain.
        self.now = grant_epoch
        group_prior_late, worker_prior_late = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            alarm_output=prior_alarm,
            run_id="run-prior-change-late",
            idempotency_key="prior-change-late",
        )
        self.now += 3700  # 16:01:40, after apparent 16:00:00 install
        pkgs_prior_late = ["com.example.app", "com.example.pre_future_gap_late"]
        calls_prior_late = []
        adb_prior_late = self._mutable_adb(
            packages=pkgs_prior_late,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.pre_future_gap_late": _dumpsys_package(
                    "com.example.pre_future_gap_late",
                    first_install="2026-12-12 16:00:00",
                    last_update="2026-12-12 16:00:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            alarm_output=prior_alarm,
            calls=calls_prior_late,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_prior_late, adb_side_effect=adb_prior_late, worker=worker_prior_late
                ),
                "quarantine",
            )
            self.assertIn("com.example.pre_future_gap_late", pkgs_prior_late)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_prior_late))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_prior_late["lease_id"],),
                )

        # 13. Absent package stamped in the future relative to cleanup clock (16:00 vs 15:01)
        #     quarantines even when current boot has zero clock changes.
        self.now = grant_epoch
        group_future, worker_future = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            run_id="run-future-ts",
            idempotency_key="future-ts",
        )
        self.now += 60
        pkgs_future = ["com.example.app", "com.example.future_ts"]
        calls_future = []
        adb_future = self._mutable_adb(
            packages=pkgs_future,
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.future_ts": _dumpsys_package(
                    "com.example.future_ts",
                    first_install="2026-12-12 16:00:00",
                    last_update="2026-12-12 16:00:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            calls=calls_future,
        )
        try:
            self.assertEqual(
                self.release_and_maintain(
                    group_future, adb_side_effect=adb_future, worker=worker_future
                ),
                "quarantine",
            )
            self.assertIn("com.example.future_ts", pkgs_future)
            self.assertFalse(any(c[1][0] == "uninstall" for c in calls_future))
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(
                    "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                    (group_future["lease_id"],),
                )

        # 14. Prior clock correction with NO absent packages does not prevent settings cleanup.
        self.now = grant_epoch
        group_prior_clean, worker_prior_clean = self.acquire_with_snapshot(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            date_output=f"{grant_epoch} +0700",
            alarm_output=prior_alarm,
            run_id="run-prior-clean",
            idempotency_key="prior-clean",
        )
        self.now += 60
        adb_prior_clean = self._mutable_adb(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "200",
            },
            alarm_output=prior_alarm,
        )
        self.assertEqual(
            self.release_and_maintain(
                group_prior_clean, adb_side_effect=adb_prior_clean, worker=worker_prior_clean
            ),
            "verifying",
        )

    def test_snapshot_gap_package_before_grant_not_removed_and_quarantines(self):
        # Test both ICT (+0700) and UTC (+0000) device clocks to ensure timezone-aware check.
        cases = [
            ("+0700", "2026-12-12 14:59:59"),
            ("+0000", "2026-12-12 07:59:59"),
        ]
        for idx, (tz, gap_install_time) in enumerate(cases):
            with self.subTest(tz=tz):
                self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
                group, worker = self.acquire_with_snapshot(
                    packages=["com.example.app"],
                    dumpsys_packages={
                        "com.example.app": _dumpsys_package(
                            "com.example.app", first_install="2026-12-10 08:00:00"
                        )
                    },
                    date_output=f"{int(self.now)} {tz}",
                    run_id=f"run-gap-{idx}",
                    idempotency_key=f"gap-{idx}",
                )
                current_packages = ["com.example.app", "com.example.gap"]
                dumpsys_map = {
                    "com.example.app": _dumpsys_package(
                        "com.example.app", first_install="2026-12-10 08:00:00"
                    ),
                    "com.example.gap": _dumpsys_package(
                        "com.example.gap",
                        first_install=gap_install_time,
                        last_update=gap_install_time,
                    ),
                }
                settings = {
                    ("global", "stay_on_while_plugged_in"): "3",
                    ("system", "screen_brightness"): "128",
                }
                calls = []
                adb = self._mutable_adb(
                    packages=current_packages,
                    dumpsys_packages=dumpsys_map,
                    settings=settings,
                    tz=tz,
                    calls=calls,
                )
                try:
                    state = self.release_and_maintain(group, adb_side_effect=adb, worker=worker)
                    self.assertEqual(state, "quarantine")
                    self.assertIn("com.example.gap", current_packages)
                    self.assertFalse(any(c[1][0] == "uninstall" for c in calls))
                finally:
                    with sqlite3.connect(self.path) as conn:
                        conn.execute(
                            "UPDATE broker_groups SET state='released' WHERE lease_id=?",
                            (group["lease_id"],),
                        )

    def test_preexisting_package_never_removed_in_every_case(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        group, worker = self.acquire_with_snapshot(
            packages=["com.example.pre1", "com.example.pre2"],
            dumpsys_packages={
                "com.example.pre1": _dumpsys_package(
                    "com.example.pre1", version_code=10, first_install="2026-12-10 08:00:00"
                ),
                "com.example.pre2": _dumpsys_package(
                    "com.example.pre2", version_code=20, first_install="2026-12-10 08:00:00"
                ),
            },
        )
        # Even if pre2 was reinstalled/updated during the lease (firstInstallTime after grant)
        # and a new package was installed, pre1 and pre2 must NEVER be uninstalled.
        self.now += 120
        current_packages = ["com.example.pre1", "com.example.pre2", "com.example.extra"]
        dumpsys_map = {
            "com.example.pre1": _dumpsys_package(
                "com.example.pre1", version_code=10, first_install="2026-12-10 08:00:00"
            ),
            "com.example.pre2": _dumpsys_package(
                "com.example.pre2",
                version_code=21,
                first_install="2026-12-12 15:01:00",
                last_update="2026-12-12 15:01:00",
            ),
            "com.example.extra": _dumpsys_package(
                "com.example.extra",
                version_code=1,
                first_install="2026-12-12 15:02:00",
                last_update="2026-12-12 15:02:00",
            ),
        }
        settings = {
            ("global", "stay_on_while_plugged_in"): "3",
            ("system", "screen_brightness"): "128",
        }
        calls = []
        adb = self._mutable_adb(
            packages=current_packages,
            dumpsys_packages=dumpsys_map,
            settings=settings,
            calls=calls,
        )
        state = self.release_and_maintain(group, adb_side_effect=adb, worker=worker)
        self.assertEqual(state, "verifying")
        self.assertEqual(current_packages, ["com.example.pre1", "com.example.pre2"])
        uninstalled = [c[1][1] for c in calls if c[1][0] == "uninstall"]
        self.assertEqual(uninstalled, ["com.example.extra"])

    def test_allowlisted_settings_restored_and_other_changed_settings_not_touched(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        group, worker = self.acquire_with_snapshot(
            settings={
                ("system", "screen_brightness"): "128",
                ("global", "stay_on_while_plugged_in"): "null",
                ("system", "screen_off_timeout"): "60000",
                ("global", "wifi_on"): "1",
            }
        )
        # During the lease, both allowlisted and non-allowlisted settings change.
        current_settings = {
            ("system", "screen_brightness"): "255",
            ("global", "stay_on_while_plugged_in"): "null",
            ("system", "screen_off_timeout"): "15000",
            ("global", "wifi_on"): "0",
            ("global", "airplane_mode_on"): "1",
            ("global", "auto_time"): "0",
            ("global", "adb_enabled"): "0",
        }
        calls = []
        adb = self._mutable_adb(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            settings=current_settings,
            calls=calls,
        )
        state = self.release_and_maintain(group, adb_side_effect=adb, worker=worker)
        self.assertEqual(state, "verifying")
        self.assertEqual(current_settings[("system", "screen_brightness")], "128")
        self.assertEqual(current_settings[("global", "stay_on_while_plugged_in")], "null")
        # Unchanged allowlisted setting (stay_on_while_plugged_in was already null) is not rewritten.
        self.assertFalse(
            any(
                c[1][:4] == ["shell", "settings", "put", "global"]
                or c[1][:4] == ["shell", "settings", "delete", "global"]
                for c in calls
            )
        )
        # Non-allowlisted settings were NOT touched (neither put nor delete nor get in clean).
        self.assertEqual(current_settings[("system", "screen_off_timeout")], "15000")
        self.assertEqual(current_settings[("global", "wifi_on")], "0")
        touched_settings = {(c[1][3], c[1][4]) for c in calls if c[1][:2] == ["shell", "settings"]}
        self.assertEqual(
            touched_settings,
            {("system", "screen_brightness"), ("global", "stay_on_while_plugged_in")},
        )

        # Also test deleting an allowlisted setting whose snapshot value was null.
        group_null, worker_null = self.acquire_with_snapshot(
            device_id="rig-2",
            settings={
                ("system", "screen_brightness"): "128",
                ("global", "stay_on_while_plugged_in"): "null",
            },
            run_id="run-null-restore",
            idempotency_key="null-restore",
        )
        current_settings_null = {
            ("system", "screen_brightness"): "128",
            ("global", "stay_on_while_plugged_in"): "3",
        }
        calls_null = []
        adb_null = self._mutable_adb(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            settings=current_settings_null,
            calls=calls_null,
        )
        self.assertEqual(
            self.release_and_maintain(group_null, adb_side_effect=adb_null, worker=worker_null),
            "verifying",
        )
        self.assertEqual(current_settings_null[("global", "stay_on_while_plugged_in")], "null")
        self.assertIn(
            ("usb-rig-2", ["shell", "settings", "delete", "global", "stay_on_while_plugged_in"]),
            calls_null,
        )

    def test_cleanup_failure_cases_and_missing_snapshot_quarantine(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        # 1. Missing snapshot row for scoped rig group fails closed to quarantine.
        group, worker = self.acquire_with_snapshot()
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM broker_snapshots WHERE lease_id=?", (group["lease_id"],))
        adb = self._mutable_adb(
            packages=["com.example.app"],
            dumpsys_packages={"com.example.app": _dumpsys_package("com.example.app")},
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
        )
        self.assertEqual(
            self.release_and_maintain(group, adb_side_effect=adb, worker=worker), "quarantine"
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?", (group["lease_id"],)
            )

        # 2. Failed uninstall quarantines.
        group2, worker2 = self.acquire_with_snapshot(
            run_id="run-fail-uninstall", idempotency_key="fail-uninstall"
        )
        adb2 = self._mutable_adb(
            packages=["com.example.app", "com.example.newapp"],
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.newapp": _dumpsys_package(
                    "com.example.newapp",
                    first_install="2026-12-12 15:02:00",
                    last_update="2026-12-12 15:02:00",
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            uninstall_result="DELETE_FAILED_INTERNAL_ERROR",
        )
        self.assertEqual(
            self.release_and_maintain(group2, adb_side_effect=adb2, worker=worker2), "quarantine"
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?", (group2["lease_id"],)
            )

        # 3. Failed setting readback quarantines.
        group3, worker3 = self.acquire_with_snapshot(
            run_id="run-fail-setting", idempotency_key="fail-setting"
        )

        def bad_setting_readback(endpoint, args, timeout):
            if args == ["forward", "--list"] or args == ["reverse", "--list"]:
                return "\n"
            if args == ["shell", "pm", "list", "packages", "-3"]:
                return "package:com.example.app\n"
            if args[:4] == ["shell", "settings", "get", "system"]:
                return "255\n"  # never changes back to 128
            if args[:4] == ["shell", "settings", "put", "system"]:
                return ""
            if args[:4] == ["shell", "settings", "get", "global"]:
                return "3\n"
            raise AssertionError(f"unexpected adb args: {args}")

        self.assertEqual(
            self.release_and_maintain(group3, adb_side_effect=bad_setting_readback, worker=worker3),
            "quarantine",
        )
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "UPDATE broker_groups SET state='released' WHERE lease_id=?", (group3["lease_id"],)
            )

        # 4. Invalid pm output or invalid device timezone quarantines without uninstalling.
        group4, worker4 = self.acquire_with_snapshot(run_id="run-bad-tz", idempotency_key="bad-tz")
        bad_tz_adb = self._mutable_adb(
            packages=["com.example.app", "com.example.newapp"],
            dumpsys_packages={
                "com.example.app": _dumpsys_package("com.example.app"),
                "com.example.newapp": _dumpsys_package(
                    "com.example.newapp", first_install="2026-12-12 15:02:00"
                ),
            },
            settings={
                ("global", "stay_on_while_plugged_in"): "3",
                ("system", "screen_brightness"): "128",
            },
            tz="UTC",  # unparseable offset
        )
        self.assertEqual(
            self.release_and_maintain(group4, adb_side_effect=bad_tz_adb, worker=worker4),
            "quarantine",
        )

    def test_multi_device_rig_group_cleans_all_devices(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        group, worker = self.acquire_with_snapshot(device_id=None, count=2)
        self.now += 60
        state_by_ep = {
            "usb-rig-1": {
                "packages": ["com.example.app", "com.example.added1"],
                "settings": {
                    ("system", "screen_brightness"): "200",
                    ("global", "stay_on_while_plugged_in"): "3",
                },
            },
            "usb-rig-2": {
                "packages": ["com.example.app", "com.example.added2"],
                "settings": {
                    ("system", "screen_brightness"): "128",
                    ("global", "stay_on_while_plugged_in"): "0",
                },
            },
        }
        dumpsys_map = {
            "com.example.app": _dumpsys_package("com.example.app"),
            "com.example.added1": _dumpsys_package(
                "com.example.added1",
                first_install="2026-12-12 15:01:00",
                last_update="2026-12-12 15:01:00",
            ),
            "com.example.added2": _dumpsys_package(
                "com.example.added2",
                first_install="2026-12-12 15:01:00",
                last_update="2026-12-12 15:01:00",
            ),
        }

        def multi_adb(endpoint, args, timeout):
            ep_state = state_by_ep[endpoint]
            return self._mutable_adb(
                packages=ep_state["packages"],
                dumpsys_packages=dumpsys_map,
                settings=ep_state["settings"],
            )(endpoint, args, timeout)

        state = self.release_and_maintain(group, adb_side_effect=multi_adb, worker=worker)
        self.assertEqual(state, "verifying")
        self.assertEqual(state_by_ep["usb-rig-1"]["packages"], ["com.example.app"])
        self.assertEqual(state_by_ep["usb-rig-2"]["packages"], ["com.example.app"])
        self.assertEqual(
            state_by_ep["usb-rig-1"]["settings"][("system", "screen_brightness")], "128"
        )
        self.assertEqual(
            state_by_ep["usb-rig-2"]["settings"][("global", "stay_on_while_plugged_in")], "3"
        )

    def test_out_of_scope_group_still_uses_legacy_broker_changes_undo(self):
        self.now = datetime(2026, 12, 12, 15, 0, 0, tzinfo=self.ict).timestamp()
        group, worker = self.acquire_with_snapshot(
            pool="root",
            device_id="root-1",
            run_id="run-root",
            idempotency_key="root-1",
        )
        self.broker.record_change(
            lease_id=group["lease_id"],
            principal="agent",
            run_id="run-root",
            change={
                "kind": "setting",
                "device_id": "root-1",
                "name": "screen_brightness",
                "before": "100",
                "after": "20",
            },
        )
        settings = {("system", "screen_brightness"): "20"}

        def root_adb(endpoint, args, timeout):
            if args == ["forward", "--list"] or args == ["reverse", "--list"]:
                return "\n"
            if args == ["shell", "settings", "get", "system", "screen_brightness"]:
                return settings[("system", "screen_brightness")] + "\n"
            if args[:5] == ["shell", "settings", "put", "system", "screen_brightness"]:
                settings[("system", "screen_brightness")] = args[5]
                return ""
            raise AssertionError(f"unexpected adb args: {args}")

        state = self.release_and_maintain(group, adb_side_effect=root_adb, worker=worker)
        self.assertEqual(state, "verifying")
        self.assertEqual(settings[("system", "screen_brightness")], "100")
        self.assertFalse(self.recovery.clean_snapshot(group, timeout=2))


if __name__ == "__main__":
    unittest.main()
