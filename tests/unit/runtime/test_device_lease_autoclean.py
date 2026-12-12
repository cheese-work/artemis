"""D2a grant-time snapshot and rig autoclean scope tests (CHE-12516 / CHE-12410)."""

from dataclasses import asdict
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
            "adb_timeout": {"raise": subprocess.TimeoutExpired("adb", 5)},
        }

        for label, fault in bad_outputs.items():
            with self.subTest(label=label):
                base_adb = _fake_adb_responder()

                def faulty_adb(endpoint, args, timeout, _fault=fault, _base=base_adb):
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

        with patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence:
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

        with patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence:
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

        with patch.object(self.recovery, "fence", side_effect=fence_ok) as mocked_fence:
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


if __name__ == "__main__":
    unittest.main()
