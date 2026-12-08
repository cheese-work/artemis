# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lease-bound host APK setup, installed-APK identity, device diagnostics, and UID-scoped SDK logs (CHE-11783).

All device operations run exclusively through :class:`~artemis.runtime.endpoint_transport.EndpointTransport`
with explicit ``-s <serial>`` argv arrays under :class:`~artemis.runtime.device_lock.DeviceExecutionLock`,
live DLP-1 broker handoff validation, and :mod:`~artemis.runtime.device_policy`. Restricted serial ``500c592``
remains unconditionally excluded without widening restricted-device allowlists.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
import uuid

from artemis._version import __version__
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbTarget
from artemis.runtime.device_lock import (
    LEASE_HANDOFF_ENV,
    MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
    DeviceBusyError,
    DeviceExecutionLock,
)
from artemis.runtime.endpoint_transport import EndpointTransport, EndpointUnreachable
from artemis.runtime.run_device_binding import RunDeviceBinding
from device_lease.transport import rpc

DLP1_JOURNAL_SOURCE_REVISION = "3db7d90b78ddca84de5b2f043f96d278e1289ef4"
RESTRICTED_EXCLUDED_SERIALS = frozenset({"500c592"})

APK_INSTALL_SCHEMA_VERSION = "artemis.apk_install.v1"
PRE_MUTATION_JOURNAL_SCHEMA_VERSION = "artemis.pre_mutation_journal.v1"
APK_IDENTITY_SCHEMA_VERSION = "artemis.apk_identity.v1"
DEVICE_DIAGNOSTICS_SCHEMA_VERSION = "artemis.device_diagnostics.v1"
SDK_LOGS_SCHEMA_VERSION = "artemis.sdk_logs.v1"

LEASE_CONTROL_SOCKET_ENV = "ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET"
FIXED_LOGCAT_SUBCOMMAND = (
    "shell",
    "logcat",
    "-b",
    "main",
    "-b",
    "crash",
    "-d",
    "-v",
    "threadtime",
    "--uid",
)
MIN_APP_UID = 10000
DEFAULT_INSTALL_TIMEOUT_SECONDS = 120.0
DEFAULT_DIAGNOSTICS_TIMEOUT_SECONDS = 30.0
DEFAULT_LOGCAT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_LOG_LINES = 5000
DEFAULT_MAX_LOG_BYTES = 2_097_152

_MIN_TIMEOUT_SECONDS = 0.1
_MAX_TIMEOUT_SECONDS = 600.0
_MIN_LOG_LINES = 1
_MAX_LOG_LINES = 50_000
_MIN_LOG_BYTES = 1024
_MAX_LOG_BYTES = 10_485_760

_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DEVICE_APK_PATH_RE = re.compile(
    r"^/(?:data|system|product|system_ext|vendor|apex)/[A-Za-z0-9._/=~-]+\.apk$"
)
_LOCALE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,3}$")
_TAG_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,64}$")
_THREADTIME_LINE_RE = re.compile(
    r"^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+(\d+)\s+([VDIWEFA])\s+([^\s:]+)\s*:\s?(.*)$"
)
_THREADTIME_STAMP_RE = re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")
_LOGCAT_BANNER_RE = re.compile(r"^--------- beginning of [A-Za-z0-9_-]+\s*$")

_BADGING_PKG_RE = re.compile(
    r"^package:\s+name='([^']+)'\s+versionCode='([^']*)'\s+versionName='([^']*)'(.*)$"
)
_BADGING_SPLIT_RE = re.compile(r"\bsplit='([^']+)'")
_BADGING_MIN_SDK_RE = re.compile(r"^(?:minSdkVersion|sdkVersion):'([^']+)'")
_BADGING_TARGET_SDK_RE = re.compile(r"^targetSdkVersion:'([^']+)'")
_BADGING_NATIVE_CODE_RE = re.compile(r"^native-code:\s*(.+)$")

_SIGNER_CERT_SHA256_RE = re.compile(
    r"^Signer #\d+ certificate SHA-256 digest:\s*([0-9a-fA-F]{64})\s*$"
)
_SIGNER_CERT_DN_RE = re.compile(r"^Signer #\d+ certificate DN:\s*(.+?)\s*$")
_SIGNER_KEY_ALG_RE = re.compile(r"^Signer #\d+ key algorithm:\s*(.+?)\s*$")
_SIGNER_KEY_SIZE_RE = re.compile(r"^Signer #\d+ key size \(bits\):\s*(\d+)\s*$")
_SIGNER_SCHEME_RE = re.compile(
    r"^Verified using (v1|v2|v3\.1|v3|v4) scheme \([^)]+\):\s*(true|false)\s*$"
)

_BEARER_SECRET_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic|Digest|Token|ApiKey)\s+[A-Za-z0-9._~+/=-]{4,}")
_JWT_SECRET_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_SAFE_EXPORT_TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,47}$")
_HEX_SECRET_TAG_RE = re.compile(r"^[0-9a-fA-F]{24,}$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CREDENTIAL_KV_RE = re.compile(
    r"""(?ix)
    (?:["']?(password|passwd|pwd|secret|client[_-]?secret|api[_-]?key|access[_-]?key|
    auth(?:orization)?|token|access[_-]?token|refresh[_-]?token|id[_-]?token|
    session(?:[_-]?id)?|cookie|set-cookie|pin|otp|passcode|ssn|email|e-mail|
    phone|mobile|tel|user(?:name)?|account|full[_-]?name|address)["']?)
    \s*([:=])\s*
    ("[^"]*"|'[^']*'|[^\s,;}]+)
    """
)
_URL_RE = re.compile(r"(?i)\bhttps?://[^\s\"'<>]+")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[-.\s]?)?(?:\(\d{2,4}\)|\d{2,4})[-.\s]\d{3,4}[-.\s]\d{3,4}(?!\d)"
)
_LONG_TOKEN_RE = re.compile(
    r"\b(?:sk|pk|rk|ghp|ghs|glpat|xox[baprs]|AIza)[A-Za-z0-9_-]{10,}\b|\b[0-9a-fA-F]{32,}\b"
)
_EXPORTED_REDACTED_LINE_RE = re.compile(
    r"^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+(\d+)\s+([VDIWEFA])\s+"
    r"([A-Za-z][A-Za-z0-9._-]{0,47})\s*:\s"
    r"\[REDACTED_BODY event=(crash|error|timeout|init_complete|init_start|config_loaded|lifecycle|unclassified) "
    r"detected=([a-z_,]+)\]$"
)

APPROVED_SDK_LOG_TAGS: frozenset[str] = frozenset(
    {
        "ActivityManager",
        "ActivityTaskManager",
        "Adjust",
        "Ads",
        "AndroidRuntime",
        "AppCompatDelegate",
        "AppLovinSdk",
        "AppsFlyer",
        "BillingClient",
        "BillingHelper",
        "Choreographer",
        "CrashlyticsCore",
        "FA",
        "FA-SVC",
        "FacebookSdk",
        "FirebaseAbt",
        "FirebaseAnalytics",
        "FirebaseApp",
        "FirebaseAuth",
        "FirebaseCrashlytics",
        "FirebaseInitProvider",
        "FirebaseInstallations",
        "FirebaseMessaging",
        "FirebasePerf",
        "FirebaseRemoteConfig",
        "FirebaseSessions",
        "FlutterActivityAndFragmentDelegate",
        "FlutterEngine",
        "FlutterEngineCxx",
        "FlutterJNI",
        "FlutterLoader",
        "FlutterRenderer",
        "FlutterView",
        "GmsClient",
        "GoogleApiActivity",
        "GoogleApiAvailability",
        "GoogleApiManager",
        "GooglePlayServicesUtil",
        "IronSource",
        "MaxSdk",
        "MobileAds",
        "OkHttp",
        "OpenGLRenderer",
        "PackageManager",
        "PlayCore",
        "ProfileInstaller",
        "RevenueCat",
        "Sentry",
        "System.err",
        "UnityAds",
        "UserMessagingPlatform",
        "Vungle",
        "WebViewFactory",
        "WorkManager",
    }
)

_THERMAL_STATUS_NAMES = {
    0: "NONE",
    1: "LIGHT",
    2: "MODERATE",
    3: "SEVERE",
    4: "CRITICAL",
    5: "EMERGENCY",
    6: "SHUTDOWN",
}

SDK_NETWORK_PARITY_LIMIT = (
    "App-UID logcat export captures local Android logd main/crash buffer entries only; "
    "the presence or absence of a log line is not standalone proof that a backend network request succeeded."
)


class SetupEvidenceConfigError(ValueError):
    """Invalid or unsafe CLI/function invocation arguments."""


class SetupEvidenceAuthorizationError(RuntimeError):
    """Missing, mismatched, denied, expired, or revoked lease/device/APK authorization."""


def _validate_serial(serial: str) -> str:
    if not isinstance(serial, str) or not _SERIAL_RE.fullmatch(serial):
        raise SetupEvidenceConfigError(
            "Explicit canonical device serial required (no whitespace, leading dash, or shell tokens)."
        )
    return serial


def _validate_package(package: str) -> str:
    if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
        raise SetupEvidenceConfigError("Explicit valid Android package name required.")
    return package


def _validate_sha256(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value.strip()):
        raise SetupEvidenceConfigError(
            f"{label} must be a 64-character hexadecimal SHA-256 digest."
        )
    return value.strip().lower()


def _validate_timeout(timeout_seconds: float) -> float:
    if (
        type(timeout_seconds) not in (int, float)
        or not math.isfinite(timeout_seconds)
        or not (_MIN_TIMEOUT_SECONDS <= float(timeout_seconds) <= _MAX_TIMEOUT_SECONDS)
    ):
        raise SetupEvidenceConfigError(
            f"timeout_seconds must be between {_MIN_TIMEOUT_SECONDS} and {_MAX_TIMEOUT_SECONDS}."
        )
    return float(timeout_seconds)


def _decode_stream(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _canonical_report_sha256(report: Mapping[str, Any], *, key_name: str = "report_sha256") -> str:
    body = {k: v for k, v in report.items() if k != key_name}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_json_with_sidecar(
    path: Path, payload: Mapping[str, Any], *, write_sidecar: bool = True
) -> str:
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    file_sha256 = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    _atomic_write_text(path, rendered)
    if write_sidecar:
        _atomic_write_text(Path(f"{path}.sha256"), f"{file_sha256}  {path.name}\n")
    return file_sha256


def _clear_stale_artifacts(out_dir: Path, names: Sequence[str]) -> None:
    if not out_dir.is_dir():
        return
    for name in names:
        (out_dir / name).unlink(missing_ok=True)


def _resolve_runner_sha() -> str | None:
    repo_root = Path(__file__).resolve().parents[2]
    deployed = repo_root / "DEPLOYED_SHA"
    if deployed.is_file():
        try:
            text = deployed.read_text(encoding="utf-8").strip()
            if text:
                return text.splitlines()[0].strip()
        except OSError:
            pass
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _resolve_android_build_tool(binary_name: str, env_override_var: str) -> str:
    override = os.getenv(env_override_var, "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
        raise SetupEvidenceAuthorizationError(
            f"Configured {env_override_var} executable is missing or not executable."
        )

    sdk_roots: list[Path] = []
    for sdk_env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        raw_sdk = os.getenv(sdk_env, "").strip()
        if raw_sdk:
            sdk_roots.append(Path(raw_sdk))
    sdk_roots.append(Path.home() / "Android" / "Sdk")
    sdk_roots.append(Path("/usr/lib/android-sdk"))

    for sdk_root in sdk_roots:
        bt_root = sdk_root / "build-tools"
        if not bt_root.is_dir():
            continue
        versions = sorted(
            (p for p in bt_root.iterdir() if p.is_dir()),
            key=lambda p: [int(x) if x.isdigit() else x for x in re.split(r"([0-9]+)", p.name)],
            reverse=True,
        )
        for ver_dir in versions:
            tool_path = ver_dir / binary_name
            if tool_path.is_file() and os.access(tool_path, os.X_OK):
                return str(tool_path.resolve())

    which_match = shutil.which(binary_name)
    if which_match and Path(which_match).is_file():
        return str(Path(which_match).resolve())

    raise SetupEvidenceAuthorizationError(
        f"Required Android build-tools binary '{binary_name}' is not installed on this host."
    )


def _precheck_apk_file(
    apk_path: Path,
    *,
    expected_sha256: str | None = None,
    mismatch_error_cls: type[
        SetupEvidenceConfigError | SetupEvidenceAuthorizationError
    ] = SetupEvidenceAuthorizationError,
    mismatch_message: str | None = None,
) -> tuple[str, int]:
    if not isinstance(apk_path, Path):
        apk_path = Path(apk_path)
    if not apk_path.is_file():
        raise SetupEvidenceConfigError(
            f"APK file does not exist or is not a regular file: {apk_path}"
        )
    if apk_path.suffix.lower() != ".apk":
        raise SetupEvidenceConfigError(f"APK path must end with .apk: {apk_path}")

    apk_sha256, size_bytes = _sha256_file(apk_path)
    if size_bytes <= 0:
        raise SetupEvidenceConfigError(f"APK file is empty: {apk_path}")
    if expected_sha256 is not None and apk_sha256 != expected_sha256:
        raise mismatch_error_cls(
            mismatch_message
            or f"Candidate APK sha256 mismatch: expected {expected_sha256}, got {apk_sha256}."
        )
    return apk_sha256, size_bytes


def _inspect_apk_on_host(
    apk_path: Path,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    if not isinstance(apk_path, Path):
        apk_path = Path(apk_path)
    apk_sha256, size_bytes = _precheck_apk_file(apk_path, expected_sha256=expected_sha256)

    aapt2_bin = _resolve_android_build_tool("aapt2", "ARTEMIS_AAPT2_PATH")
    apksigner_bin = _resolve_android_build_tool("apksigner", "ARTEMIS_APKSIGNER_PATH")

    try:
        badging_proc = subprocess.run(
            [aapt2_bin, "dump", "badging", str(apk_path)],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupEvidenceAuthorizationError(f"Host aapt2 inspection failed: {exc}") from exc
    if badging_proc.returncode != 0:
        raise SetupEvidenceAuthorizationError(
            f"Host aapt2 dump badging rejected APK (exit {badging_proc.returncode})."
        )

    pkg_name: str | None = None
    version_code: int | None = None
    version_name: str | None = None
    split_name: str | None = None
    min_sdk: int | None = None
    target_sdk: int | None = None
    abis: list[str] = []

    for line in badging_proc.stdout.splitlines():
        pkg_match = _BADGING_PKG_RE.match(line.strip())
        if pkg_match is not None:
            pkg_name = pkg_match.group(1).strip()
            raw_vc = pkg_match.group(2).strip()
            if raw_vc:
                if not raw_vc.isdigit():
                    raise SetupEvidenceAuthorizationError(
                        f"APK versionCode is not a non-negative integer: {raw_vc!r}"
                    )
                version_code = int(raw_vc)
            version_name = pkg_match.group(3)
            split_match = _BADGING_SPLIT_RE.search(pkg_match.group(4))
            if split_match is not None:
                split_name = split_match.group(1).strip()
            continue
        min_match = _BADGING_MIN_SDK_RE.match(line.strip())
        if min_match is not None and min_match.group(1).isdigit():
            min_sdk = int(min_match.group(1))
            continue
        target_match = _BADGING_TARGET_SDK_RE.match(line.strip())
        if target_match is not None and target_match.group(1).isdigit():
            target_sdk = int(target_match.group(1))
            continue
        native_match = _BADGING_NATIVE_CODE_RE.match(line.strip())
        if native_match is not None:
            abis = [tok.strip("'") for tok in native_match.group(1).split() if tok.strip("'")]

    if not pkg_name or not _PACKAGE_RE.fullmatch(pkg_name):
        raise SetupEvidenceAuthorizationError("APK manifest did not declare a valid package name.")

    try:
        signer_proc = subprocess.run(
            [apksigner_bin, "verify", "--verbose", "--print-certs", str(apk_path)],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupEvidenceAuthorizationError(f"Host apksigner verification failed: {exc}") from exc
    if signer_proc.returncode != 0:
        raise SetupEvidenceAuthorizationError(
            f"Host apksigner rejected APK signature (exit {signer_proc.returncode})."
        )

    signer_sha256s: list[str] = []
    signer_dns: list[str] = []
    key_algorithms: list[str] = []
    key_sizes: list[int] = []
    schemes: dict[str, bool] = {}
    verifies_header = False

    for raw_line in signer_proc.stdout.splitlines():
        stripped = raw_line.strip()
        if stripped == "Verifies":
            verifies_header = True
            continue
        scheme_match = _SIGNER_SCHEME_RE.match(stripped)
        if scheme_match is not None:
            schemes[scheme_match.group(1)] = scheme_match.group(2) == "true"
            continue
        cert_match = _SIGNER_CERT_SHA256_RE.match(stripped)
        if cert_match is not None:
            signer_sha256s.append(cert_match.group(1).lower())
            continue
        dn_match = _SIGNER_CERT_DN_RE.match(stripped)
        if dn_match is not None:
            signer_dns.append(dn_match.group(1))
            continue
        alg_match = _SIGNER_KEY_ALG_RE.match(stripped)
        if alg_match is not None:
            key_algorithms.append(alg_match.group(1))
            continue
        size_match = _SIGNER_KEY_SIZE_RE.match(stripped)
        if size_match is not None:
            key_sizes.append(int(size_match.group(1)))

    if not verifies_header or not signer_sha256s:
        raise SetupEvidenceAuthorizationError(
            "Host apksigner output missing verification confirmation or certificate SHA-256 digest."
        )

    return {
        "sha256": apk_sha256,
        "size_bytes": size_bytes,
        "package": pkg_name,
        "version_code": version_code,
        "version_name": version_name,
        "split_name": split_name,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "abis": abis,
        "apksigner": {
            "verified": True,
            "schemes": schemes,
            "signer_count": len(signer_sha256s),
            "signer_sha256s": signer_sha256s,
            "certificate_dns": signer_dns,
            "key_algorithms": key_algorithms,
            "key_sizes_bits": key_sizes,
        },
    }


def validate_run_lease_handoff(
    *,
    serial: str,
    require_lease_handoff: bool = True,
    require_work_phase: bool = False,
    expected_lease_id: str | None = None,
    expected_issue_id: str | None = None,
    expected_device_id: str | None = None,
    expected_lease_run_id: str | None = None,
    check_broker_status: bool = False,
    rpc_fn: Callable[[str | Path, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Validate run-bound DLP-1 broker lease handoff before any device access.

    Never embeds secret handoff JSON, socket paths, or ``MULTICA_RUN_BINDING_ID`` in the
    returned metadata or raised error messages.
    """
    if os.getenv("ARTEMIS_CHAT_SESSION_ID"):
        raise SetupEvidenceConfigError("Lease-bound commands do not support chat sessions.")
    if os.getenv("ARTEMIS_CLOUD_MODE") == "1":
        raise SetupEvidenceConfigError("Lease-bound commands do not support cloud mode.")

    clean_serial = _validate_serial(serial)
    if clean_serial in RESTRICTED_EXCLUDED_SERIALS:
        raise SetupEvidenceAuthorizationError(
            f"Restricted phone '{clean_serial}' is excluded from setup and evidence commands."
        )
    if not device_policy.enabled():
        try:
            if device_policy.is_restricted(clean_serial):
                raise SetupEvidenceAuthorizationError(
                    f"Restricted serial '{clean_serial}' is excluded."
                )
        except OSError as exc:
            raise SetupEvidenceAuthorizationError(
                "Could not verify restricted-device lease store."
            ) from exc

    raw_handoff = os.getenv(LEASE_HANDOFF_ENV)
    if not raw_handoff:
        if require_lease_handoff:
            raise SetupEvidenceAuthorizationError(
                f"{LEASE_HANDOFF_ENV} must be present and bound to this run."
            )
        return None

    try:
        parsed = json.loads(raw_handoff)
    except json.JSONDecodeError as exc:
        raise SetupEvidenceAuthorizationError(f"{LEASE_HANDOFF_ENV} is not valid JSON.") from exc

    required_keys = {"socket", "lease_id", "device_id", "issue_id", "generation", "phase"}
    if not isinstance(parsed, dict) or set(parsed) != required_keys:
        raise SetupEvidenceAuthorizationError(
            f"{LEASE_HANDOFF_ENV} payload lacks exact required DLP-1 handoff fields."
        )

    socket_raw = parsed["socket"]
    lease_id = parsed["lease_id"]
    device_id = parsed["device_id"]
    issue_id = parsed["issue_id"]
    generation = parsed["generation"]
    phase = parsed["phase"]

    if (
        not isinstance(socket_raw, str)
        or not socket_raw.strip()
        or not Path(socket_raw).is_absolute()
    ):
        raise SetupEvidenceAuthorizationError(
            "Broker lease handoff socket must be an absolute path."
        )
    if any(not isinstance(v, str) or not v.strip() for v in (lease_id, device_id, issue_id)):
        raise SetupEvidenceAuthorizationError(
            "Broker lease handoff lease_id, device_id, and issue_id must be non-empty strings."
        )
    if type(generation) is not int or generation < 1:
        raise SetupEvidenceAuthorizationError(
            "Broker lease handoff generation must be a positive integer."
        )
    allowed_phases = {"work"} if require_work_phase else {"work", "qualification"}
    if phase not in allowed_phases:
        raise SetupEvidenceAuthorizationError(
            f"Broker lease handoff phase '{phase}' is not admitted for this operation."
        )

    agent_id = os.getenv("MULTICA_AGENT_ID", "").strip()
    lease_run_id = os.getenv("MULTICA_TASK_ID", "").strip()
    binding_id = os.getenv("MULTICA_RUN_BINDING_ID", "").strip()
    if not agent_id or not lease_run_id:
        raise SetupEvidenceAuthorizationError(
            "MULTICA_AGENT_ID and MULTICA_TASK_ID are required for run-bound lease verification."
        )

    if expected_lease_id is not None and expected_lease_id.strip() != lease_id:
        raise SetupEvidenceAuthorizationError(
            "Broker handoff lease_id mismatches requested --lease-id."
        )
    if expected_issue_id is not None and expected_issue_id.strip() != issue_id:
        raise SetupEvidenceAuthorizationError(
            "Broker handoff issue_id mismatches requested --issue-id."
        )
    if expected_device_id is not None and expected_device_id.strip() != device_id:
        raise SetupEvidenceAuthorizationError(
            "Broker handoff device_id mismatches requested --device-id."
        )
    if expected_lease_run_id is not None and expected_lease_run_id.strip() != lease_run_id:
        raise SetupEvidenceAuthorizationError(
            "MULTICA_TASK_ID mismatches requested --lease-run-id."
        )

    if check_broker_status:
        guard_path = os.getenv(DeviceExecutionLock.ADMISSION_GUARD_ENV, "").strip()
        claims_db = os.getenv("ARTEMIS_DEVICE_CLAIMS_DB", "").strip()
        if (
            not binding_id
            or not guard_path
            or not claims_db
            or not Path(guard_path).is_file()
            or not Path(claims_db).is_file()
            or not Path(socket_raw).exists()
        ):
            raise SetupEvidenceAuthorizationError(
                "Broker admission guard, claims database, socket, or run binding is unavailable."
            )
        active_rpc = rpc_fn if rpc_fn is not None else rpc
        try:
            status_resp = active_rpc(
                socket_raw,
                {
                    "op": "status",
                    "args": {
                        "lease_id": lease_id,
                        "principal": agent_id,
                        "run_id": lease_run_id,
                    },
                },
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise SetupEvidenceAuthorizationError(
                "Could not verify live lease status with broker."
            ) from exc
        if not isinstance(status_resp, dict) or "code" in status_resp:
            code = (
                status_resp.get("code", "invalid_response")
                if isinstance(status_resp, dict)
                else "invalid_response"
            )
            raise SetupEvidenceAuthorizationError(
                f"Broker refused live lease status check ({code})."
            )
        if status_resp.get("state") != "active":
            raise SetupEvidenceAuthorizationError(
                f"Broker lease is not active (state={status_resp.get('state')!r})."
            )
        if status_resp.get("access_phase") not in {"work", "starting"}:
            raise SetupEvidenceAuthorizationError(
                f"Broker lease access_phase={status_resp.get('access_phase')!r} is not admitted."
            )
        if status_resp.get("issue_id") and status_resp.get("issue_id") != issue_id:
            raise SetupEvidenceAuthorizationError(
                "Broker lease issue_id mismatches handoff issue_id."
            )
        devices = status_resp.get("devices")
        matched_serial = isinstance(devices, list) and any(
            isinstance(d, dict)
            and d.get("device_id") == device_id
            and d.get("endpoint") == clean_serial
            for d in devices
        )
        if not matched_serial:
            raise SetupEvidenceAuthorizationError(
                f"Broker lease does not grant serial '{clean_serial}' for device '{device_id}'."
            )

    return {
        "handoff_present": True,
        "handoff_verified": True,
        "lease_id": lease_id,
        "device_id": device_id,
        "issue_id": issue_id,
        "generation": generation,
        "phase": phase,
        "agent_id": agent_id,
        "lease_run_id": lease_run_id,
    }


def _leased_transport_run(
    *,
    transport: Any,
    lock: Any,
    handoff_active: bool,
    argv: Sequence[str],
    timeout_seconds: float,
) -> subprocess.CompletedProcess:
    """Revalidate the broker lease immediately before EVERY device command."""
    if handoff_active and not lock.validate_handoff():
        raise SetupEvidenceAuthorizationError(
            "Broker execution lease handoff is no longer admitted."
        )
    try:
        return transport.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (
        device_policy.DevicePolicyDenied,
        device_policy.LeftTestApp,
        EndpointUnreachable,
        OSError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise SetupEvidenceAuthorizationError(str(exc)) from exc


def _parse_pm_paths(stdout: str, stderr: str, returncode: int, *, allow_missing: bool) -> list[str]:
    combined = f"{stdout}\n{stderr}"
    if any(
        marker in combined
        for marker in ("SecurityException", "DeadObjectException", "Error:", "Exception occurred")
    ):
        raise SetupEvidenceAuthorizationError("Package manager query returned a device error.")
    paths: list[str] = []
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not stripped.startswith("package:"):
            raise SetupEvidenceAuthorizationError(f"Malformed pm path output line: {stripped!r}")
        apk_dev_path = stripped[len("package:") :].strip()
        if ".." in apk_dev_path.split("/") or not _DEVICE_APK_PATH_RE.fullmatch(apk_dev_path):
            raise SetupEvidenceAuthorizationError(
                f"Unsafe or invalid device APK path returned by pm path: {apk_dev_path!r}"
            )
        paths.append(apk_dev_path)
    if not paths:
        if allow_missing:
            return []
        raise SetupEvidenceAuthorizationError(
            f"Target package is not installed on device (pm path exit={returncode})."
        )
    return paths


def _parse_dumpsys_package(stdout: str, package: str) -> dict[str, Any]:
    in_packages_section = False
    in_pkg_block = False
    in_dexopt_block = False
    in_pkg_dexopt = False

    uids: set[int] = set()
    version_code: int | None = None
    version_name: str | None = None
    min_sdk: int | None = None
    target_sdk: int | None = None
    primary_abi: str | None = None
    compiler_filter: str | None = None
    compilation_reason: str | None = None
    instruction_set: str | None = None

    pkg_header = f"Package [{package}]"
    dexopt_pkg_header = f"[{package}]"

    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            in_packages_section = stripped == "Packages:"
            in_dexopt_block = stripped == "Dexopt state:"
            in_pkg_block = False
            in_pkg_dexopt = False
            continue
        if in_packages_section:
            if indent <= 2 and stripped.startswith("Package ["):
                in_pkg_block = stripped.startswith(pkg_header)
                continue
            if not in_pkg_block:
                continue
            for uid_match in re.finditer(r"\b(?:userId|appId)=(\d+)\b", stripped):
                uids.add(int(uid_match.group(1)))
            vc_match = re.search(r"\bversionCode=(\d+)\b", stripped)
            if vc_match is not None:
                version_code = int(vc_match.group(1))
            min_match = re.search(r"\bminSdk=(\d+)\b", stripped)
            if min_match is not None:
                min_sdk = int(min_match.group(1))
            target_match = re.search(r"\btargetSdk=(\d+)\b", stripped)
            if target_match is not None:
                target_sdk = int(target_match.group(1))
            if stripped.startswith("versionName="):
                version_name = stripped.split("=", 1)[1].strip()
            if stripped.startswith("primaryCpuAbi="):
                raw_abi = stripped.split("=", 1)[1].strip()
                if raw_abi and raw_abi != "null":
                    primary_abi = raw_abi
        elif in_dexopt_block:
            if indent <= 2 and stripped.startswith("[") and stripped.endswith("]"):
                in_pkg_dexopt = stripped == dexopt_pkg_header
                continue
            if not in_pkg_dexopt:
                continue
            dex_match = re.match(
                r"^([A-Za-z0-9_-]+):\s*\[status=([^\]]+)\](?:\s*\[reason=([^\]]+)\])?",
                stripped,
            )
            if dex_match is not None and compiler_filter is None:
                instruction_set = dex_match.group(1).strip()
                compiler_filter = dex_match.group(2).strip()
                compilation_reason = (
                    dex_match.group(3).strip() if dex_match.group(3) is not None else None
                )

    found = version_code is not None or bool(uids)
    return {
        "found": found,
        "uids": sorted(uids),
        "version_code": version_code,
        "version_name": version_name,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "primary_abi": primary_abi,
        "compiler_filter": compiler_filter,
        "compilation_reason": compilation_reason,
        "instruction_set": instruction_set,
    }


def _pull_and_inspect_device_apks(
    *,
    transport: Any,
    lock: Any,
    handoff_active: bool,
    serial: str,
    device_apk_paths: Sequence[str],
    staging_parent: Path,
    timeout_seconds: float,
) -> list[dict[str, Any]]:
    staging_dir = staging_parent / f".pulled-apks-{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    inspected: list[dict[str, Any]] = []
    try:
        for index, dev_path in enumerate(device_apk_paths):
            local_dest = staging_dir / f"pulled_{index}.apk"
            pull_done = _leased_transport_run(
                transport=transport,
                lock=lock,
                handoff_active=handoff_active,
                argv=["-s", serial, "pull", dev_path, str(local_dest)],
                timeout_seconds=timeout_seconds,
            )
            if (
                pull_done.returncode != 0
                or not local_dest.is_file()
                or local_dest.stat().st_size <= 0
            ):
                raise SetupEvidenceAuthorizationError(
                    f"Failed to pull installed APK '{dev_path}' from '{serial}' (exit={pull_done.returncode})."
                )
            meta = _inspect_apk_on_host(local_dest)
            local_dest.unlink(missing_ok=True)
            inspected.append(
                {
                    "device_path": dev_path,
                    "is_base": meta["split_name"] is None,
                    **meta,
                }
            )
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
    return inspected


def _build_test_summary(
    assertions: Sequence[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    failed_items = [
        {
            "kind": item["kind"],
            "item_text": item["item_text"],
            "evidence": item["evidence"],
        }
        for item in assertions
        if item["status"] != "passed"
    ]
    passed_count = sum(1 for item in assertions if item["status"] == "passed")
    failed_count = len(failed_items)
    summary_status = "passed" if failed_count == 0 and passed_count > 0 else "failed"
    test_summary = {
        "task_status": "completed",
        "passed": passed_count,
        "failed": failed_count,
        "inconclusive": 0,
        "unchecked": 0,
        "retired": 0,
        "failed_items": failed_items,
        "retired_items": [],
    }
    return summary_status, test_summary


def _resolve_ids(run_id: str | None, session_id: str | None) -> tuple[str, str]:
    effective_session = (session_id or os.getenv("ARTEMIS_SESSION_ID") or str(uuid.uuid4())).strip()
    effective_run = (run_id or effective_session).strip()
    if not effective_session or not effective_run:
        raise SetupEvidenceConfigError("run_id and session_id must be non-empty.")
    return effective_run, effective_session


# ---------------------------------------------------------------------------
# Deliverable 1: Standalone Lease-Bound APK Install / Update
# ---------------------------------------------------------------------------


def install_apk_leased(
    *,
    serial: str,
    package: str,
    apk_path: Path,
    expected_apk_sha256: str,
    expected_signer_sha256: str,
    output_dir: Path,
    expected_version_code: int | None = None,
    expected_version_name: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    lease_id: str | None = None,
    issue_id: str | None = None,
    device_id: str | None = None,
    lease_run_id: str | None = None,
    control_socket: Path | None = None,
    principal: str | None = None,
    timeout_seconds: float = DEFAULT_INSTALL_TIMEOUT_SECONDS,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
    rpc_fn: Callable[[str | Path, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a lease-bound, data-preserving APK install/update with DLP-1 pre-mutation journaling."""
    out_dir = Path(output_dir)
    report_artifacts = (
        "apk_install.json",
        "apk_install.json.sha256",
        "apksigner_receipt.json",
        "run_outcome.json",
    )
    all_artifacts = (
        *report_artifacts,
        "pre_mutation_journal.json",
        "pre_mutation_journal.json.sha256",
    )
    _clear_stale_artifacts(out_dir, all_artifacts)

    clean_serial = _validate_serial(serial)
    clean_package = _validate_package(package)
    clean_apk_sha = _validate_sha256(expected_apk_sha256, "expected_apk_sha256")
    clean_signer_sha = _validate_sha256(expected_signer_sha256, "expected_signer_sha256")
    clean_timeout = _validate_timeout(timeout_seconds)
    effective_run_id, effective_session_id = _resolve_ids(run_id, session_id)

    if app_pin is not None and _validate_sha256(app_pin, "app_pin") != clean_apk_sha:
        raise SetupEvidenceConfigError(
            "--app-pin must match --expected-apk-sha256 when both are set."
        )
    if expected_version_code is not None and (
        type(expected_version_code) is not int or expected_version_code < 0
    ):
        raise SetupEvidenceConfigError("expected_version_code must be a non-negative integer.")

    handoff_meta = validate_run_lease_handoff(
        serial=clean_serial,
        require_lease_handoff=True,
        require_work_phase=True,
        expected_lease_id=lease_id,
        expected_issue_id=issue_id,
        expected_device_id=device_id,
        expected_lease_run_id=lease_run_id,
    )
    assert handoff_meta is not None

    raw_ctrl = (
        str(control_socket)
        if control_socket is not None
        else os.getenv(LEASE_CONTROL_SOCKET_ENV, "").strip()
    )
    if not raw_ctrl or not Path(raw_ctrl).is_absolute() or not Path(raw_ctrl).exists():
        raise SetupEvidenceAuthorizationError(
            "DLP-1 control socket (--control-socket or ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET) "
            "is required for non-destructive pre-mutation record-change journaling."
        )

    resolved_apk = Path(apk_path).resolve()
    _precheck_apk_file(resolved_apk, expected_sha256=clean_apk_sha)

    def _validate_candidate_host_apk() -> dict[str, Any]:
        inspected = _inspect_apk_on_host(resolved_apk, expected_sha256=clean_apk_sha)
        if inspected["package"] != clean_package:
            raise SetupEvidenceAuthorizationError(
                f"Candidate APK package '{inspected['package']}' mismatches locked package '{clean_package}'."
            )
        if clean_signer_sha not in inspected["apksigner"]["signer_sha256s"]:
            raise SetupEvidenceAuthorizationError(
                "Candidate APK signer certificate SHA-256 does not match --expected-signer-sha256."
            )
        if expected_version_code is not None and inspected["version_code"] != expected_version_code:
            raise SetupEvidenceAuthorizationError(
                f"Candidate APK versionCode {inspected['version_code']} != expected {expected_version_code}."
            )
        if expected_version_name is not None and inspected["version_name"] != expected_version_name:
            raise SetupEvidenceAuthorizationError(
                f"Candidate APK versionName {inspected['version_name']!r} != expected {expected_version_name!r}."
            )
        if type(inspected["version_code"]) is not int or inspected["version_code"] < 0:
            raise SetupEvidenceAuthorizationError(
                "Candidate APK lacks a valid non-negative integer versionCode for DLP-1 app_preserve journal."
            )
        return inspected

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"apk-install: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None
    lock_acquired = False
    install_attempted = False
    succeeded = False

    try:
        try:
            active_lock.acquire(
                blocking=False,
                admission_timeout=MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
            )
            lock_acquired = True
        except DeviceBusyError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise SetupEvidenceAuthorizationError(
                f"Could not evaluate device policy: {exc}"
            ) from exc

        # 1. Host APK inspection runs before any ADB call on unrestricted phones, while
        # restricted phones enforce device_policy.authorize first (writing command_receipt.json).
        if restricted is None:
            host_apk = _validate_candidate_host_apk()
            pm_pre = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "pm", "path", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
        else:
            pm_pre = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "pm", "path", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
            host_apk = _validate_candidate_host_apk()
        pre_paths = _parse_pm_paths(
            _decode_stream(pm_pre.stdout),
            _decode_stream(pm_pre.stderr),
            pm_pre.returncode,
            allow_missing=True,
        )
        was_installed = len(pre_paths) > 0
        pre_pkg_info: dict[str, Any] = {
            "was_installed": was_installed,
            "apk_paths": pre_paths,
            "version_code": None,
            "version_name": None,
        }
        if was_installed:
            dumpsys_pre = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "dumpsys", "package", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
            parsed_pre = _parse_dumpsys_package(_decode_stream(dumpsys_pre.stdout), clean_package)
            pre_pkg_info["version_code"] = parsed_pre["version_code"]
            pre_pkg_info["version_name"] = parsed_pre["version_name"]
            if parsed_pre["version_code"] is None:
                raise SetupEvidenceAuthorizationError(
                    f"Could not determine installed integer versionCode for '{clean_package}' "
                    "required by DLP-1 app_preserve pre-mutation journal."
                )
            if (
                host_apk["version_code"] is not None
                and host_apk["version_code"] < parsed_pre["version_code"]
            ):
                raise SetupEvidenceAuthorizationError(
                    f"Version downgrade refused: installed versionCode={parsed_pre['version_code']} "
                    f"> candidate versionCode={host_apk['version_code']}."
                )
        if type(host_apk["version_code"]) is not int or host_apk["version_code"] < 0:
            raise SetupEvidenceAuthorizationError(
                "Candidate APK lacks a valid non-negative integer versionCode for DLP-1 app_preserve journal."
            )

        # 2. Mandatory non-destructive DLP-1 pre-mutation change journal (kind='app_preserve',
        # allowed_remove=False) under the same issue/run/lease BEFORE install -r.
        # Destructive automatic recovery (allowed_remove=True / adb uninstall) is unconditionally forbidden;
        # if an un-repinned broker refuses app_preserve, fail closed before any device mutation.
        if not active_lock.validate_handoff():
            raise SetupEvidenceAuthorizationError(
                "Broker execution lease handoff is no longer admitted."
            )

        effective_principal = (principal or handoff_meta["agent_id"]).strip()
        active_rpc = rpc_fn if rpc_fn is not None else rpc
        change_payload = {
            "kind": "app_preserve",
            "device_id": handoff_meta["device_id"],
            "package": clean_package,
            "was_installed": was_installed,
            "before_version_code": pre_pkg_info["version_code"] if was_installed else None,
            "target_version_code": host_apk["version_code"],
            "target_sha256": host_apk["sha256"],
            "allowed_remove": False,
        }
        try:
            rpc_resp = active_rpc(
                raw_ctrl,
                {
                    "op": "record-change",
                    "args": {
                        "lease_id": handoff_meta["lease_id"],
                        "principal": effective_principal,
                        "run_id": handoff_meta["lease_run_id"],
                        "change": change_payload,
                    },
                },
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise SetupEvidenceAuthorizationError(
                "Failed to record non-destructive pre-mutation record-change with DLP-1 control socket."
            ) from exc
        if rpc_resp != {"recorded": True}:
            err_code = rpc_resp.get("code") if isinstance(rpc_resp, dict) else None
            code_suffix = f" ({err_code})" if isinstance(err_code, str) and err_code else ""
            raise SetupEvidenceAuthorizationError(
                f"DLP-1 broker refused non-destructive pre-mutation record-change{code_suffix}; "
                "refusing APK install without a compatible non-destructive broker record."
            )
        broker_journal_record: dict[str, Any] = {
            "mode": "preserve-data",
            "dlp1_source_revision": DLP1_JOURNAL_SOURCE_REVISION,
            "broker_rpc_sent": True,
            "broker_recorded": True,
            "change": change_payload,
        }

        journal: dict[str, Any] = {
            "schema_version": PRE_MUTATION_JOURNAL_SCHEMA_VERSION,
            "recorded_at_utc": datetime.now(UTC).isoformat(),
            "dlp1_source_revision": DLP1_JOURNAL_SOURCE_REVISION,
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "package": clean_package,
            "lease_binding": handoff_meta,
            "pre_state": pre_pkg_info,
            "target_apk": {
                "sha256": host_apk["sha256"],
                "size_bytes": host_apk["size_bytes"],
                "package": host_apk["package"],
                "version_code": host_apk["version_code"],
                "version_name": host_apk["version_name"],
                "signer_sha256s": host_apk["apksigner"]["signer_sha256s"],
            },
            "install_semantics": {
                "mode": "install_replace_preserve_data",
                "argv_flags": ["-r"],
                "clear_data": False,
                "allow_downgrade": False,
                "uninstall_on_signature_mismatch": False,
                "grant_runtime_permissions": False,
            },
            "broker_record_change": broker_journal_record,
            "undo_obligations": {
                "automatic_destructive_recovery": False,
                "on_install_failure": (
                    "Do not run adb uninstall or pm clear; inspect pre_state and installed apk-identity, "
                    "release the lease, and escalate signature/version conflicts to the Android device squad leader."
                ),
                "on_rollback_needed": (
                    "If pre_state.was_installed is true and versionCode was unchanged, re-install the pinned "
                    "baseline APK via lease-bound 'artemis apk-install' (-r); if versionCode increased, "
                    "hold for leader-directed quarantine disposition rather than uninstalling user/profile data."
                ),
            },
        }
        journal["journal_sha256"] = _canonical_report_sha256(journal, key_name="journal_sha256")
        journal_path = out_dir / "pre_mutation_journal.json"
        _atomic_write_json_with_sidecar(journal_path, journal)

        # 3. Execute data-preserving install -r (revalidates lease immediately before spawn)
        install_attempted = True
        install_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "install", "-r", str(resolved_apk)],
            timeout_seconds=clean_timeout,
        )
        inst_out = _decode_stream(install_done.stdout)
        inst_err = _decode_stream(install_done.stderr)
        combined_inst = f"{inst_out}\n{inst_err}"
        has_success_line = any(line.strip() == "Success" for line in inst_out.splitlines())
        has_failure_token = any(
            tok in combined_inst
            for tok in ("Failure [", "INSTALL_FAILED_", "INSTALL_PARSE_FAILED_", "Exception")
        )
        install_cmd_ok = install_done.returncode == 0 and has_success_line and not has_failure_token

        assertions: list[dict[str, Any]] = [
            {
                "kind": "assert",
                "item_text": "adb install -r completed with Success and zero destructive flags",
                "status": "passed" if install_cmd_ok else "failed",
                "evidence": (
                    f"exit_code={install_done.returncode}, success_line={has_success_line}, "
                    f"failure_token={has_failure_token}"
                ),
            }
        ]

        post_identity: dict[str, Any] = {
            "verified": False,
            "apk_paths": [],
            "pulled_base_sha256": None,
            "signer_sha256s": [],
            "version_code": None,
            "version_name": None,
        }

        if install_cmd_ok:
            pm_post = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "pm", "path", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
            post_paths = _parse_pm_paths(
                _decode_stream(pm_post.stdout),
                _decode_stream(pm_post.stderr),
                pm_post.returncode,
                allow_missing=True,
            )
            dumpsys_post = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "dumpsys", "package", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
            parsed_post = _parse_dumpsys_package(_decode_stream(dumpsys_post.stdout), clean_package)
            pulled_apks = (
                _pull_and_inspect_device_apks(
                    transport=active_transport,
                    lock=active_lock,
                    handoff_active=True,
                    serial=clean_serial,
                    device_apk_paths=post_paths,
                    staging_parent=out_dir,
                    timeout_seconds=clean_timeout,
                )
                if post_paths
                else []
            )

            single_apk_ok = len(pulled_apks) == 1 and pulled_apks[0]["is_base"]
            pulled_base = pulled_apks[0] if single_apk_ok else None
            sha_ok = pulled_base is not None and pulled_base["sha256"] == clean_apk_sha
            pkg_ok = (
                pulled_base is not None
                and pulled_base["package"] == clean_package
                and parsed_post["version_code"] == host_apk["version_code"]
            )
            sig_ok = (
                pulled_base is not None
                and clean_signer_sha in pulled_base["apksigner"]["signer_sha256s"]
            )

            assertions.extend(
                [
                    {
                        "kind": "assert",
                        "item_text": "Installed package resolves to single base APK with no unexpected splits",
                        "status": "passed" if single_apk_ok else "failed",
                        "evidence": f"apk_count={len(post_paths)}",
                    },
                    {
                        "kind": "assert",
                        "item_text": "Pulled installed APK bytes SHA-256 matches pinned input APK",
                        "status": "passed" if sha_ok else "failed",
                        "evidence": (
                            f"pulled_sha256={pulled_base['sha256'] if pulled_base else 'unavailable'}, "
                            f"expected={clean_apk_sha}"
                        ),
                    },
                    {
                        "kind": "assert",
                        "item_text": "Pulled installed APK package, versionCode, and apksigner cert match pinned APK",
                        "status": "passed" if (pkg_ok and sig_ok) else "failed",
                        "evidence": (
                            f"pkg_ok={pkg_ok}, signer_ok={sig_ok}, "
                            f"installed_version_code={parsed_post['version_code']}"
                        ),
                    },
                ]
            )
            post_identity = {
                "verified": bool(single_apk_ok and sha_ok and pkg_ok and sig_ok),
                "apk_paths": post_paths,
                "pulled_base_sha256": pulled_base["sha256"] if pulled_base else None,
                "signer_sha256s": (
                    pulled_base["apksigner"]["signer_sha256s"] if pulled_base else []
                ),
                "version_code": parsed_post["version_code"],
                "version_name": parsed_post["version_name"],
            }
            if pulled_base is not None:
                _atomic_write_json_with_sidecar(
                    out_dir / "apksigner_receipt.json",
                    {
                        "package": pulled_base["package"],
                        "apk_sha256": pulled_base["sha256"],
                        "apksigner": pulled_base["apksigner"],
                    },
                    write_sidecar=False,
                )

        summary_status, test_summary = _build_test_summary(assertions)
        report: dict[str, Any] = {
            "schema_version": APK_INSTALL_SCHEMA_VERSION,
            "operation": "lease_bound_apk_install",
            "recorded_at_utc": datetime.now(UTC).isoformat(),
            "dlp1_source_revision": DLP1_JOURNAL_SOURCE_REVISION,
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "endpoint_identity": endpoint.identity,
            "package": clean_package,
            "lease_binding": handoff_meta,
            "pins": {
                "runner_version": __version__,
                "runner_sha": _resolve_runner_sha(),
                "case_pin": case_pin,
                "app_pin": app_pin or clean_apk_sha,
                "expected_apk_sha256": clean_apk_sha,
                "expected_signer_sha256": clean_signer_sha,
            },
            "candidate_apk": host_apk,
            "pre_mutation_journal": {
                "path": journal_path.name,
                "journal_sha256": journal["journal_sha256"],
                "broker_cleanup_mode": "preserve-data",
                "broker_change_kind": "app_preserve",
                "broker_rpc_sent": True,
                "broker_recorded": True,
                "allowed_remove": False,
            },
            "install_execution": {
                "argv_flags": ["install", "-r"],
                "exit_code": install_done.returncode,
                "install_command_succeeded": install_cmd_ok,
            },
            "post_install_identity": post_identity,
            "summary": {
                "status": summary_status,
                "was_preexisting_update": was_installed,
                "data_preserved": True,
                "verified_installed_sha256": post_identity["pulled_base_sha256"],
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)
        report_path = out_dir / "apk_install.json"
        _atomic_write_json_with_sidecar(report_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "apk_install": {
                "schema_version": APK_INSTALL_SCHEMA_VERSION,
                "report_path": report_path.name,
                "report_sha256": report["report_sha256"],
                "journal_path": journal_path.name,
                "journal_sha256": journal["journal_sha256"],
                "serial": clean_serial,
                "package": clean_package,
                "summary": report["summary"],
            },
        }
        _atomic_write_json_with_sidecar(
            out_dir / "run_outcome.json", run_outcome, write_sidecar=False
        )
        succeeded = True
        return {
            "report_path": str(report_path),
            "report_sha256": report["report_sha256"],
            "journal_path": str(journal_path),
            "journal_sha256": journal["journal_sha256"],
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        cleanup_error: (
            OSError | subprocess.SubprocessError | device_policy.DevicePolicyDenied | None
        ) = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            if lock_acquired:
                active_lock.release()
        if not succeeded or cleanup_error is not None:
            _clear_stale_artifacts(
                out_dir,
                report_artifacts if install_attempted else all_artifacts,
            )
        if cleanup_error is not None:
            raise cleanup_error


def verify_apk_install_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    expected_apk_sha256: str | None = None,
    expected_signer_sha256: str | None = None,
) -> dict[str, Any]:
    """Fail-closed verify a persisted ``apk_install.json`` report."""
    report = _load_and_verify_common_report(
        report_path,
        expected_schema=APK_INSTALL_SCHEMA_VERSION,
        expected_operation="lease_bound_apk_install",
        serial=serial,
        package=package,
        run_id=run_id,
    )
    if report.get("summary", {}).get("status") != "passed":
        raise ValueError("APK install report summary status is not 'passed'.")
    pmj = report.get("pre_mutation_journal")
    if (
        not isinstance(pmj, dict)
        or pmj.get("broker_change_kind") != "app_preserve"
        or pmj.get("broker_rpc_sent") is not True
        or pmj.get("broker_recorded") is not True
        or pmj.get("allowed_remove") is not False
    ):
        raise ValueError(
            "APK install report lacks confirmed non-destructive DLP-1 app_preserve record-change evidence."
        )
    post = report.get("post_install_identity")
    if not isinstance(post, dict) or post.get("verified") is not True:
        raise ValueError("APK install report lacks verified post-install identity.")
    if expected_apk_sha256 is not None:
        clean_sha = _validate_sha256(expected_apk_sha256, "expected_apk_sha256")
        if post.get("pulled_base_sha256") != clean_sha:
            raise ValueError("APK install report pulled_base_sha256 mismatches expected SHA-256.")
    if expected_signer_sha256 is not None:
        clean_sig = _validate_sha256(expected_signer_sha256, "expected_signer_sha256")
        if clean_sig not in (post.get("signer_sha256s") or []):
            raise ValueError("APK install report signer_sha256s mismatches expected signer.")
    return report


# ---------------------------------------------------------------------------
# Deliverable 2: Installed-APK Identity Command
# ---------------------------------------------------------------------------


def inspect_installed_apk_identity(
    *,
    serial: str,
    package: str,
    output_dir: Path,
    apk_path: Path | None = None,
    split_apk_paths: Sequence[Path] = (),
    expected_apk_sha256: str | None = None,
    expected_signer_sha256: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    lease_id: str | None = None,
    issue_id: str | None = None,
    device_id: str | None = None,
    lease_run_id: str | None = None,
    require_lease_handoff: bool = True,
    timeout_seconds: float = DEFAULT_INSTALL_TIMEOUT_SECONDS,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
) -> dict[str, Any]:
    """Pull, hash, and apksigner-verify every installed APK for ``package`` against pinned inputs."""
    out_dir = Path(output_dir)
    artifact_names = (
        "apk_identity.json",
        "apk_identity.json.sha256",
        "apksigner_receipt.json",
        "run_outcome.json",
    )
    _clear_stale_artifacts(out_dir, artifact_names)

    clean_serial = _validate_serial(serial)
    clean_package = _validate_package(package)
    clean_timeout = _validate_timeout(timeout_seconds)
    effective_run_id, effective_session_id = _resolve_ids(run_id, session_id)
    if not require_lease_handoff:
        raise SetupEvidenceConfigError("require_lease_handoff must be True for apk-identity.")

    # Never infer installed identity or comparison expectation from --app-pin metadata alone.
    if apk_path is None and expected_apk_sha256 is None:
        raise SetupEvidenceConfigError(
            "Explicit --apk-path or --expected-apk-sha256 is required (never inferred from --app-pin)."
        )

    handoff_meta = validate_run_lease_handoff(
        serial=clean_serial,
        require_lease_handoff=True,
        expected_lease_id=lease_id,
        expected_issue_id=issue_id,
        expected_device_id=device_id,
        expected_lease_run_id=lease_run_id,
    )

    clean_expected_sha = (
        _validate_sha256(expected_apk_sha256, "expected_apk_sha256")
        if expected_apk_sha256 is not None
        else None
    )
    explicit_expected_signer = (
        _validate_sha256(expected_signer_sha256, "expected_signer_sha256")
        if expected_signer_sha256 is not None
        else None
    )
    resolved_base_apk = Path(apk_path).resolve() if apk_path is not None else None
    resolved_split_apks = [Path(p).resolve() for p in split_apk_paths]
    if resolved_base_apk is not None:
        _precheck_apk_file(
            resolved_base_apk,
            expected_sha256=clean_expected_sha,
            mismatch_error_cls=SetupEvidenceConfigError,
            mismatch_message="--apk-path SHA-256 does not match --expected-apk-sha256.",
        )
    for resolved_split in resolved_split_apks:
        _precheck_apk_file(resolved_split)

    def _inspect_pinned_inputs() -> tuple[
        dict[str, Any] | None, list[dict[str, Any]], str, str | None
    ]:
        base_meta = (
            _inspect_apk_on_host(resolved_base_apk) if resolved_base_apk is not None else None
        )
        splits_meta = [_inspect_apk_on_host(p) for p in resolved_split_apks]
        if base_meta is not None and base_meta["package"] != clean_package:
            raise SetupEvidenceConfigError(
                f"Pinned input APK package '{base_meta['package']}' != '{clean_package}'."
            )
        for split_meta in splits_meta:
            if split_meta["package"] != clean_package or split_meta["split_name"] is None:
                raise SetupEvidenceConfigError(
                    "Each --split-apk-path must be a valid split APK for the same --locked-app."
                )
        eff_base_sha = (
            clean_expected_sha
            if clean_expected_sha is not None
            else (base_meta["sha256"] if base_meta is not None else "")
        )
        eff_signer = (
            explicit_expected_signer
            if explicit_expected_signer is not None
            else (base_meta["apksigner"]["signer_sha256s"][0] if base_meta is not None else None)
        )
        return base_meta, splits_meta, eff_base_sha, eff_signer

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"apk-identity: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None
    lock_acquired = False
    succeeded = False

    try:
        try:
            active_lock.acquire(
                blocking=False,
                admission_timeout=MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
            )
            lock_acquired = True
        except DeviceBusyError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise SetupEvidenceAuthorizationError(
                f"Could not evaluate device policy: {exc}"
            ) from exc

        if restricted is None:
            (
                pinned_base_meta,
                pinned_splits_meta,
                effective_expected_base_sha,
                clean_expected_signer,
            ) = _inspect_pinned_inputs()
            pm_done = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "pm", "path", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
        else:
            pm_done = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "pm", "path", clean_package],
                timeout_seconds=min(clean_timeout, 30.0),
            )
            (
                pinned_base_meta,
                pinned_splits_meta,
                effective_expected_base_sha,
                clean_expected_signer,
            ) = _inspect_pinned_inputs()
        device_paths = _parse_pm_paths(
            _decode_stream(pm_done.stdout),
            _decode_stream(pm_done.stderr),
            pm_done.returncode,
            allow_missing=False,
        )

        dumpsys_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "package", clean_package],
            timeout_seconds=min(clean_timeout, 30.0),
        )
        parsed_pkg = _parse_dumpsys_package(_decode_stream(dumpsys_done.stdout), clean_package)

        pulled_apks = _pull_and_inspect_device_apks(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            serial=clean_serial,
            device_apk_paths=device_paths,
            staging_parent=out_dir,
            timeout_seconds=clean_timeout,
        )

        base_entries = [item for item in pulled_apks if item["is_base"]]
        split_entries = [item for item in pulled_apks if not item["is_base"]]
        expected_total_count = 1 + len(pinned_splits_meta)

        split_set_ok = (
            len(base_entries) == 1
            and len(pulled_apks) == expected_total_count
            and (
                not pinned_splits_meta
                or sorted(s["sha256"] for s in split_entries)
                == sorted(s["sha256"] for s in pinned_splits_meta)
            )
        )
        pulled_base = base_entries[0] if len(base_entries) == 1 else None
        base_sha_ok = (
            pulled_base is not None and pulled_base["sha256"] == effective_expected_base_sha
        )
        pkg_match_ok = (
            pulled_base is not None
            and all(item["package"] == clean_package for item in pulled_apks)
            and parsed_pkg["found"] is True
            and (
                pinned_base_meta is None
                or (
                    pulled_base["version_code"] == pinned_base_meta["version_code"]
                    and pulled_base["version_name"] == pinned_base_meta["version_name"]
                )
            )
        )
        signer_ok = pulled_base is not None and all(
            item["apksigner"]["verified"]
            and item["apksigner"]["signer_sha256s"] == pulled_base["apksigner"]["signer_sha256s"]
            and (
                clean_expected_signer is None
                or clean_expected_signer in item["apksigner"]["signer_sha256s"]
            )
            for item in pulled_apks
        )

        assertions = [
            {
                "kind": "assert",
                "item_text": "Installed APK path set matches expected base/split set with no unexpected split APKs",
                "status": "passed" if split_set_ok else "failed",
                "evidence": (
                    f"installed_apks={len(pulled_apks)} (base={len(base_entries)}, "
                    f"splits={len(split_entries)}), expected_total={expected_total_count}"
                ),
            },
            {
                "kind": "assert",
                "item_text": "Pulled base APK bytes SHA-256 matches pinned input APK",
                "status": "passed" if base_sha_ok else "failed",
                "evidence": (
                    f"pulled_base_sha256={pulled_base['sha256'] if pulled_base else 'none'}, "
                    f"expected={effective_expected_base_sha}"
                ),
            },
            {
                "kind": "assert",
                "item_text": "Installed package name and version match pinned input APK",
                "status": "passed" if pkg_match_ok else "failed",
                "evidence": (
                    f"package={pulled_base['package'] if pulled_base else 'none'}, "
                    f"version_code={pulled_base['version_code'] if pulled_base else 'none'}"
                ),
            },
            {
                "kind": "assert",
                "item_text": "Host apksigner verified pulled APK(s) and certificate SHA-256",
                "status": "passed" if signer_ok else "failed",
                "evidence": (
                    f"signers={pulled_base['apksigner']['signer_sha256s'] if pulled_base else []}"
                ),
            },
        ]

        summary_status, test_summary = _build_test_summary(assertions)
        signer_receipt = {
            "serial": clean_serial,
            "package": clean_package,
            "run_id": effective_run_id,
            "apks": [
                {
                    "device_path": item["device_path"],
                    "sha256": item["sha256"],
                    "size_bytes": item["size_bytes"],
                    "split_name": item["split_name"],
                    "apksigner": item["apksigner"],
                }
                for item in pulled_apks
            ],
        }
        _atomic_write_json_with_sidecar(
            out_dir / "apksigner_receipt.json", signer_receipt, write_sidecar=False
        )

        report: dict[str, Any] = {
            "schema_version": APK_IDENTITY_SCHEMA_VERSION,
            "operation": "installed_apk_identity",
            "recorded_at_utc": datetime.now(UTC).isoformat(),
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "endpoint_identity": endpoint.identity,
            "package": clean_package,
            "lease_binding": handoff_meta,
            "pins": {
                "runner_version": __version__,
                "runner_sha": _resolve_runner_sha(),
                "case_pin": case_pin,
                "app_pin": app_pin,
                "expected_base_sha256": effective_expected_base_sha,
                "expected_signer_sha256": clean_expected_signer,
            },
            "pinned_input": {
                "base_apk": pinned_base_meta,
                "split_apks": pinned_splits_meta,
            },
            "installed": {
                "apk_count": len(pulled_apks),
                "base_sha256": pulled_base["sha256"] if pulled_base else None,
                "signer_sha256s": (
                    pulled_base["apksigner"]["signer_sha256s"] if pulled_base else []
                ),
                "version_code": pulled_base["version_code"] if pulled_base else None,
                "version_name": pulled_base["version_name"] if pulled_base else None,
                "dumpsys_package": {
                    "version_code": parsed_pkg["version_code"],
                    "version_name": parsed_pkg["version_name"],
                    "min_sdk": parsed_pkg["min_sdk"],
                    "target_sdk": parsed_pkg["target_sdk"],
                    "primary_abi": parsed_pkg["primary_abi"],
                },
                "apks": pulled_apks,
            },
            "summary": {
                "status": summary_status,
                "apk_count": len(pulled_apks),
                "unexpected_splits": not split_set_ok,
                "base_sha256_matched": base_sha_ok,
                "signer_matched": signer_ok,
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)
        report_path = out_dir / "apk_identity.json"
        _atomic_write_json_with_sidecar(report_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "apk_identity": {
                "schema_version": APK_IDENTITY_SCHEMA_VERSION,
                "report_path": report_path.name,
                "report_sha256": report["report_sha256"],
                "serial": clean_serial,
                "package": clean_package,
                "summary": report["summary"],
            },
        }
        _atomic_write_json_with_sidecar(
            out_dir / "run_outcome.json", run_outcome, write_sidecar=False
        )
        succeeded = True
        return {
            "report_path": str(report_path),
            "report_sha256": report["report_sha256"],
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        cleanup_error: (
            OSError | subprocess.SubprocessError | device_policy.DevicePolicyDenied | None
        ) = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            if lock_acquired:
                active_lock.release()
        if not succeeded or cleanup_error is not None:
            _clear_stale_artifacts(out_dir, artifact_names)
        if cleanup_error is not None:
            raise cleanup_error


def verify_apk_identity_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    expected_apk_sha256: str | None = None,
    expected_signer_sha256: str | None = None,
) -> dict[str, Any]:
    """Fail-closed verify a persisted ``apk_identity.json`` report."""
    report = _load_and_verify_common_report(
        report_path,
        expected_schema=APK_IDENTITY_SCHEMA_VERSION,
        expected_operation="installed_apk_identity",
        serial=serial,
        package=package,
        run_id=run_id,
    )
    if report.get("summary", {}).get("status") != "passed":
        raise ValueError("APK identity report summary status is not 'passed'.")
    installed = report.get("installed")
    if not isinstance(installed, dict) or not installed.get("base_sha256"):
        raise ValueError("APK identity report lacks pulled base_sha256 evidence.")
    if expected_apk_sha256 is not None:
        clean_sha = _validate_sha256(expected_apk_sha256, "expected_apk_sha256")
        if installed.get("base_sha256") != clean_sha:
            raise ValueError("APK identity report base_sha256 mismatches expected SHA-256.")
    if expected_signer_sha256 is not None:
        clean_sig = _validate_sha256(expected_signer_sha256, "expected_signer_sha256")
        if clean_sig not in (installed.get("signer_sha256s") or []):
            raise ValueError("APK identity report signer_sha256s mismatches expected signer.")
    return report


# ---------------------------------------------------------------------------
# Deliverable 3: Bounded Read-Only Device & ART/Dexopt Diagnostics
# ---------------------------------------------------------------------------


def _field_ok(value: Any) -> dict[str, Any]:
    return {"value": value, "status": "ok"}


def _field_unavailable(reason: str) -> dict[str, Any]:
    return {"value": None, "status": "unavailable", "reason": reason}


def _probe_prop(
    *,
    transport: Any,
    lock: Any,
    serial: str,
    prop_name: str,
    timeout_seconds: float,
) -> tuple[str | None, str | None]:
    done = _leased_transport_run(
        transport=transport,
        lock=lock,
        handoff_active=True,
        argv=["-s", serial, "shell", "getprop", prop_name],
        timeout_seconds=timeout_seconds,
    )
    if done.returncode != 0:
        return None, f"nonzero_exit:{done.returncode}"
    val = _decode_stream(done.stdout).strip()
    if not val:
        return None, "empty_or_unsupported"
    return val, None


def collect_device_diagnostics(
    *,
    serial: str,
    package: str,
    output_dir: Path,
    require_installed_app: bool = True,
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    lease_id: str | None = None,
    issue_id: str | None = None,
    device_id: str | None = None,
    lease_run_id: str | None = None,
    require_lease_handoff: bool = True,
    timeout_seconds: float = DEFAULT_DIAGNOSTICS_TIMEOUT_SECONDS,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
) -> dict[str, Any]:
    """Collect bounded read-only device class/API/ABI, battery/thermal/display/memory, and ART/dexopt facts."""
    out_dir = Path(output_dir)
    artifact_names = (
        "device_diagnostics.json",
        "device_diagnostics.json.sha256",
        "run_outcome.json",
    )
    _clear_stale_artifacts(out_dir, artifact_names)

    clean_serial = _validate_serial(serial)
    clean_package = _validate_package(package)
    clean_timeout = _validate_timeout(timeout_seconds)
    effective_run_id, effective_session_id = _resolve_ids(run_id, session_id)
    if not require_lease_handoff:
        raise SetupEvidenceConfigError("require_lease_handoff must be True for device-diagnostics.")

    handoff_meta = validate_run_lease_handoff(
        serial=clean_serial,
        require_lease_handoff=True,
        expected_lease_id=lease_id,
        expected_issue_id=issue_id,
        expected_device_id=device_id,
        expected_lease_run_id=lease_run_id,
    )

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"device-diagnostics: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None
    lock_acquired = False
    succeeded = False

    try:
        try:
            active_lock.acquire(
                blocking=False,
                admission_timeout=MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
            )
            lock_acquired = True
        except DeviceBusyError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise SetupEvidenceAuthorizationError(
                f"Could not evaluate device policy: {exc}"
            ) from exc

        # 1. Fixed safe getprop queries (no unfiltered getprop dump)
        prop_names = (
            "ro.product.manufacturer",
            "ro.product.brand",
            "ro.product.model",
            "ro.product.device",
            "ro.hardware",
            "ro.soc.model",
            "ro.build.version.sdk",
            "ro.build.version.release",
            "ro.build.fingerprint",
            "ro.product.cpu.abi",
            "ro.product.cpu.abilist",
            "persist.sys.locale",
            "ro.product.locale",
        )
        props: dict[str, tuple[str | None, str | None]] = {}
        for pname in prop_names:
            props[pname] = _probe_prop(
                transport=active_transport,
                lock=active_lock,
                serial=clean_serial,
                prop_name=pname,
                timeout_seconds=clean_timeout,
            )

        def _str_field(key: str) -> dict[str, Any]:
            val, err = props[key]
            return _field_ok(val) if val is not None else _field_unavailable(err or "unavailable")

        sdk_raw, sdk_err = props["ro.build.version.sdk"]
        api_level_field = (
            _field_ok(int(sdk_raw))
            if sdk_raw is not None and sdk_raw.isdigit() and int(sdk_raw) > 0
            else _field_unavailable(sdk_err or "malformed_sdk_int")
        )
        abilist_raw, abilist_err = props["ro.product.cpu.abilist"]
        abilist_vals = (
            [item.strip() for item in abilist_raw.split(",") if item.strip()] if abilist_raw else []
        )
        abilist_field = (
            _field_ok(abilist_vals)
            if abilist_vals
            else _field_unavailable(abilist_err or "empty_abilist")
        )

        locale_raw = props["persist.sys.locale"][0] or props["ro.product.locale"][0]
        locale_field = (
            _field_ok(locale_raw)
            if locale_raw and _LOCALE_TAG_RE.fullmatch(locale_raw)
            else _field_unavailable("empty_or_invalid_locale_tag")
        )

        # 2. Memory (/proc/meminfo)
        mem_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "cat", "/proc/meminfo"],
            timeout_seconds=clean_timeout,
        )
        mem_map: dict[str, int] = {}
        if mem_done.returncode == 0:
            for line in _decode_stream(mem_done.stdout).splitlines():
                m = re.match(
                    r"^(MemTotal|MemFree|MemAvailable|SwapTotal|SwapFree):\s*(\d+)\s*kB",
                    line.strip(),
                )
                if m is not None:
                    mem_map[m.group(1)] = int(m.group(2))

        def _mem_field(name: str) -> dict[str, Any]:
            return (
                _field_ok(mem_map[name])
                if name in mem_map
                else _field_unavailable("missing_from_proc_meminfo")
            )

        # 3. CPU present cores & scaling_governor (read-only)
        cpu_present_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "cat", "/sys/devices/system/cpu/present"],
            timeout_seconds=clean_timeout,
        )
        cpu_present_val = (
            _decode_stream(cpu_present_done.stdout).strip()
            if cpu_present_done.returncode == 0
            else ""
        )
        cpu_present_field = (
            _field_ok(cpu_present_val)
            if re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", cpu_present_val)
            else _field_unavailable("sysfs_cpu_present_unavailable")
        )

        gov_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=[
                "-s",
                clean_serial,
                "shell",
                "cat",
                "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor",
            ],
            timeout_seconds=clean_timeout,
        )
        gov_val = _decode_stream(gov_done.stdout).strip() if gov_done.returncode == 0 else ""
        gov_field = (
            _field_ok(gov_val)
            if gov_val and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", gov_val)
            else _field_unavailable("permission_denied_or_unsupported")
        )

        # 4. Battery (dumpsys battery)
        bat_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "battery"],
            timeout_seconds=clean_timeout,
        )
        bat_level: int | None = None
        bat_scale: int | None = None
        bat_temp_c: float | None = None
        bat_status: int | None = None
        plugged_sources: list[str] = []
        if bat_done.returncode == 0:
            for line in _decode_stream(bat_done.stdout).splitlines():
                s = line.strip()
                for src_label, key_prefix in (
                    ("ac", "AC powered:"),
                    ("usb", "USB powered:"),
                    ("wireless", "Wireless powered:"),
                ):
                    if s.startswith(key_prefix) and s.split(":", 1)[1].strip().lower() == "true":
                        plugged_sources.append(src_label)
                if s.startswith("level:") and s.split(":", 1)[1].strip().isdigit():
                    bat_level = int(s.split(":", 1)[1].strip())
                elif s.startswith("scale:") and s.split(":", 1)[1].strip().isdigit():
                    bat_scale = int(s.split(":", 1)[1].strip())
                elif s.startswith("status:") and s.split(":", 1)[1].strip().isdigit():
                    bat_status = int(s.split(":", 1)[1].strip())
                elif s.startswith("temperature:") and re.fullmatch(
                    r"-?\d+", s.split(":", 1)[1].strip()
                ):
                    bat_temp_c = round(int(s.split(":", 1)[1].strip()) / 10.0, 1)

        # 5. Thermal (dumpsys thermalservice)
        therm_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "thermalservice"],
            timeout_seconds=clean_timeout,
        )
        therm_code: int | None = None
        therm_override: bool | None = None
        if therm_done.returncode == 0:
            for line in _decode_stream(therm_done.stdout).splitlines():
                s = line.strip()
                tm = re.match(r"^(?:Thermal Status|Current Status):\s*(\d+)\s*$", s)
                if tm is not None:
                    therm_code = int(tm.group(1))
                om = re.match(r"^IsStatusOverride:\s*(true|false)\s*$", s, re.IGNORECASE)
                if om is not None:
                    therm_override = om.group(1).lower() == "true"

        # 6. Display & animation scales (wm size, wm density, dumpsys power, settings get global)
        wm_size_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "wm", "size"],
            timeout_seconds=clean_timeout,
        )
        phys_size: str | None = None
        over_size: str | None = None
        if wm_size_done.returncode == 0:
            for line in _decode_stream(wm_size_done.stdout).splitlines():
                pm = re.match(r"^Physical size:\s*(\d+x\d+)\s*$", line.strip())
                if pm is not None:
                    phys_size = pm.group(1)
                om = re.match(r"^Override size:\s*(\d+x\d+)\s*$", line.strip())
                if om is not None:
                    over_size = om.group(1)

        wm_dens_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "wm", "density"],
            timeout_seconds=clean_timeout,
        )
        phys_dens: int | None = None
        over_dens: int | None = None
        if wm_dens_done.returncode == 0:
            for line in _decode_stream(wm_dens_done.stdout).splitlines():
                pm = re.match(r"^Physical density:\s*(\d+)\s*$", line.strip())
                if pm is not None:
                    phys_dens = int(pm.group(1))
                om = re.match(r"^Override density:\s*(\d+)\s*$", line.strip())
                if om is not None:
                    over_dens = int(om.group(1))

        power_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "power"],
            timeout_seconds=clean_timeout,
        )
        wakefulness: str | None = None
        screen_state: str | None = None
        if power_done.returncode == 0:
            for line in _decode_stream(power_done.stdout).splitlines():
                s = line.strip()
                wm = re.search(r"\bmWakefulness=([A-Za-z]+)\b", s)
                if wm is not None and wakefulness is None:
                    wakefulness = wm.group(1)
                dm = re.search(r"Display Power:\s*state=([A-Z_]+)\b", s)
                if dm is not None and screen_state is None:
                    screen_state = dm.group(1)

        anim_scales: dict[str, dict[str, Any]] = {}
        for scale_key in (
            "window_animation_scale",
            "transition_animation_scale",
            "animator_duration_scale",
        ):
            sc_done = _leased_transport_run(
                transport=active_transport,
                lock=active_lock,
                handoff_active=True,
                argv=["-s", clean_serial, "shell", "settings", "get", "global", scale_key],
                timeout_seconds=clean_timeout,
            )
            raw_sc = _decode_stream(sc_done.stdout).strip() if sc_done.returncode == 0 else ""
            if re.fullmatch(r"\d+(?:\.\d+)?", raw_sc):
                anim_scales[scale_key] = _field_ok(float(raw_sc))
            else:
                anim_scales[scale_key] = _field_unavailable("unset_or_unavailable")

        # 7. ART / dexopt facts for locked_app
        pkg_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "package", clean_package],
            timeout_seconds=clean_timeout,
        )
        parsed_dex = _parse_dumpsys_package(_decode_stream(pkg_done.stdout), clean_package)

        mandatory_device_ok = (
            api_level_field["status"] == "ok"
            and props["ro.product.model"][0] is not None
            and props["ro.product.cpu.abi"][0] is not None
            and "MemTotal" in mem_map
        )
        app_dex_ok = (not require_installed_app) or parsed_dex["found"]

        assertions = [
            {
                "kind": "assert",
                "item_text": "Mandatory read-only device identity (model, API level, primary ABI, MemTotal) collected",
                "status": "passed" if mandatory_device_ok else "failed",
                "evidence": (
                    f"api={api_level_field['value']}, model={props['ro.product.model'][0]}, "
                    f"abi={props['ro.product.cpu.abi'][0]}, mem_total_kb={mem_map.get('MemTotal')}"
                ),
            },
            {
                "kind": "assert",
                "item_text": f"Target package '{clean_package}' package/dexopt diagnostics resolved",
                "status": "passed" if app_dex_ok else "failed",
                "evidence": (
                    f"package_found={parsed_dex['found']}, "
                    f"compiler_filter={parsed_dex['compiler_filter'] or 'unavailable'}"
                ),
            },
        ]
        summary_status, test_summary = _build_test_summary(assertions)

        report: dict[str, Any] = {
            "schema_version": DEVICE_DIAGNOSTICS_SCHEMA_VERSION,
            "operation": "read_only_device_diagnostics",
            "recorded_at_utc": datetime.now(UTC).isoformat(),
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "endpoint_identity": endpoint.identity,
            "package": clean_package,
            "lease_binding": handoff_meta,
            "pins": {
                "runner_version": __version__,
                "runner_sha": _resolve_runner_sha(),
                "case_pin": case_pin,
                "app_pin": app_pin,
            },
            "mutated_device_state": False,
            "device": {
                "manufacturer": _str_field("ro.product.manufacturer"),
                "brand": _str_field("ro.product.brand"),
                "model": _str_field("ro.product.model"),
                "device": _str_field("ro.product.device"),
                "hardware": _str_field("ro.hardware"),
                "soc_model": _str_field("ro.soc.model"),
                "api_level": api_level_field,
                "android_release": _str_field("ro.build.version.release"),
                "build_fingerprint": _str_field("ro.build.fingerprint"),
                "primary_abi": _str_field("ro.product.cpu.abi"),
                "supported_abis": abilist_field,
                "locale": locale_field,
            },
            "cpu": {
                "present_cores": cpu_present_field,
                "scaling_governor": gov_field,
            },
            "memory": {
                "mem_total_kb": _mem_field("MemTotal"),
                "mem_free_kb": _mem_field("MemFree"),
                "mem_available_kb": _mem_field("MemAvailable"),
                "swap_total_kb": _mem_field("SwapTotal"),
                "swap_free_kb": _mem_field("SwapFree"),
            },
            "battery": {
                "level": _field_ok(bat_level)
                if bat_level is not None
                else _field_unavailable("unavailable"),
                "scale": _field_ok(bat_scale)
                if bat_scale is not None
                else _field_unavailable("unavailable"),
                "temperature_c": (
                    _field_ok(bat_temp_c)
                    if bat_temp_c is not None
                    else _field_unavailable("unavailable")
                ),
                "status_code": (
                    _field_ok(bat_status)
                    if bat_status is not None
                    else _field_unavailable("unavailable")
                ),
                "plugged": _field_ok(plugged_sources or ["none"])
                if bat_done.returncode == 0
                else _field_unavailable("unavailable"),
            },
            "thermal": {
                "thermal_status": (
                    _field_ok(
                        {
                            "code": therm_code,
                            "name": _THERMAL_STATUS_NAMES.get(therm_code, "UNKNOWN"),
                        }
                    )
                    if therm_code is not None
                    else _field_unavailable("thermalservice_unsupported_or_empty")
                ),
                "is_status_override": (
                    _field_ok(therm_override)
                    if therm_override is not None
                    else _field_unavailable("thermalservice_unsupported_or_empty")
                ),
            },
            "display": {
                "physical_size": (
                    _field_ok(phys_size)
                    if phys_size is not None
                    else _field_unavailable("unavailable")
                ),
                "override_size": (
                    _field_ok(over_size)
                    if over_size is not None
                    else _field_unavailable("none_set")
                ),
                "physical_density_dpi": (
                    _field_ok(phys_dens)
                    if phys_dens is not None
                    else _field_unavailable("unavailable")
                ),
                "override_density_dpi": (
                    _field_ok(over_dens)
                    if over_dens is not None
                    else _field_unavailable("none_set")
                ),
                "wakefulness": (
                    _field_ok(wakefulness)
                    if wakefulness is not None
                    else _field_unavailable("unavailable")
                ),
                "screen_power_state": (
                    _field_ok(screen_state)
                    if screen_state is not None
                    else _field_unavailable("unavailable")
                ),
                "animation_scales": anim_scales,
            },
            "art_dexopt": {
                "package_installed": _field_ok(parsed_dex["found"]),
                "version_code": (
                    _field_ok(parsed_dex["version_code"])
                    if parsed_dex["version_code"] is not None
                    else _field_unavailable("package_not_installed_or_unreadable")
                ),
                "version_name": (
                    _field_ok(parsed_dex["version_name"])
                    if parsed_dex["version_name"] is not None
                    else _field_unavailable("package_not_installed_or_unreadable")
                ),
                "primary_abi": (
                    _field_ok(parsed_dex["primary_abi"])
                    if parsed_dex["primary_abi"] is not None
                    else _field_unavailable("unavailable")
                ),
                "instruction_set": (
                    _field_ok(parsed_dex["instruction_set"])
                    if parsed_dex["instruction_set"] is not None
                    else _field_unavailable("dexopt_state_unavailable")
                ),
                "compiler_filter": (
                    _field_ok(parsed_dex["compiler_filter"])
                    if parsed_dex["compiler_filter"] is not None
                    else _field_unavailable("dexopt_state_unavailable")
                ),
                "compilation_reason": (
                    _field_ok(parsed_dex["compilation_reason"])
                    if parsed_dex["compilation_reason"] is not None
                    else _field_unavailable("dexopt_state_unavailable")
                ),
            },
            "summary": {
                "status": summary_status,
                "mandatory_device_identity_ok": mandatory_device_ok,
                "package_dexopt_ok": app_dex_ok,
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)
        report_path = out_dir / "device_diagnostics.json"
        _atomic_write_json_with_sidecar(report_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "device_diagnostics": {
                "schema_version": DEVICE_DIAGNOSTICS_SCHEMA_VERSION,
                "report_path": report_path.name,
                "report_sha256": report["report_sha256"],
                "serial": clean_serial,
                "package": clean_package,
                "summary": report["summary"],
            },
        }
        _atomic_write_json_with_sidecar(
            out_dir / "run_outcome.json", run_outcome, write_sidecar=False
        )
        succeeded = True
        return {
            "report_path": str(report_path),
            "report_sha256": report["report_sha256"],
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        cleanup_error: (
            OSError | subprocess.SubprocessError | device_policy.DevicePolicyDenied | None
        ) = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            if lock_acquired:
                active_lock.release()
        if not succeeded or cleanup_error is not None:
            _clear_stale_artifacts(out_dir, artifact_names)
        if cleanup_error is not None:
            raise cleanup_error


def verify_device_diagnostics_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
) -> dict[str, Any]:
    """Fail-closed verify a persisted ``device_diagnostics.json`` report."""
    report = _load_and_verify_common_report(
        report_path,
        expected_schema=DEVICE_DIAGNOSTICS_SCHEMA_VERSION,
        expected_operation="read_only_device_diagnostics",
        serial=serial,
        package=package,
        run_id=run_id,
    )
    if report.get("mutated_device_state") is not False:
        raise ValueError("Device diagnostics report did not attest mutated_device_state=false.")
    if report.get("summary", {}).get("status") != "passed":
        raise ValueError("Device diagnostics report summary status is not 'passed'.")
    return report


# ---------------------------------------------------------------------------
# Deliverable 4: Standalone App-UID-Scoped SDK Log Export
# ---------------------------------------------------------------------------


def _classify_sdk_event(raw_msg: str) -> str:
    lower = raw_msg.lower()
    if any(k in lower for k in ("fatal exception", "crash", "sigsegv", "sigabrt")):
        return "crash"
    if any(k in lower for k in ("timeout", "timed out")):
        return "timeout"
    if any(k in lower for k in ("error", "exception", "failed", "failure")):
        return "error"
    if any(k in lower for k in ("initialized", "init complete", "ready", "completed")):
        return "init_complete"
    if any(k in lower for k in ("initializing", "init start", "starting")):
        return "init_start"
    if "config" in lower:
        return "config_loaded"
    if any(k in lower for k in ("oncreate", "onstart", "onresume", "unlocked")):
        return "lifecycle"
    return "unclassified"


def _detect_sensitive_categories(text: str, env_secrets: Sequence[str]) -> list[str]:
    found: set[str] = set()
    for secret in env_secrets:
        if secret and secret in text:
            found.add("env_secret")
    if _AUTH_SCHEME_RE.search(text) or _BEARER_SECRET_RE.search(text):
        found.add("bearer_token")
    if _JWT_SECRET_RE.search(text):
        found.add("jwt")
    if _EMAIL_RE.search(text):
        found.add("email")
    if _CREDENTIAL_KV_RE.search(text):
        found.add("credential")
    if _URL_RE.search(text):
        found.add("url")
    if _PHONE_RE.search(text):
        found.add("phone")
    if _LONG_TOKEN_RE.search(text):
        found.add("token")
    return sorted(found)


def _sanitize_log_tag(tag_name: str, env_secrets: Sequence[str] = ()) -> tuple[str, bool]:
    """Retain only fixed approved SDK/framework tag literals; redact every unapproved tag."""
    _ = env_secrets
    if tag_name in APPROVED_SDK_LOG_TAGS:
        return tag_name, False
    return "REDACTED_TAG", True


def _scrub_secret_tokens(line: str, env_secrets: Sequence[str] = ()) -> tuple[str, int]:
    """Enforce privacy-safe log scrubbing that strips arbitrary threadtime message bodies and PII/credentials."""
    match = _THREADTIME_LINE_RE.match(line)
    if match is not None:
        ts_str, pid_str, tid_str, lvl_str, raw_tag, raw_msg = match.groups()
        safe_tag, tag_redacted = _sanitize_log_tag(raw_tag, env_secrets)
        categories = _detect_sensitive_categories(raw_msg, env_secrets)
        event_cls = _classify_sdk_event(raw_msg)
        detected_str = ",".join(categories) if categories else "none"
        sanitized_line = (
            f"{ts_str} {pid_str} {tid_str} {lvl_str} {safe_tag}: "
            f"[REDACTED_BODY event={event_cls} detected={detected_str}]"
        )
        redaction_count = (
            (1 if tag_redacted else 0) + len(categories) + (1 if raw_msg.strip() else 0)
        )
        return sanitized_line, redaction_count

    redactions = 0
    cleaned = line
    for secret in env_secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED_ENV_SECRET]")
            redactions += 1
    cleaned, n_auth = _AUTH_SCHEME_RE.subn(r"\1 [REDACTED_TOKEN]", cleaned)
    redactions += n_auth
    cleaned, n_jwt = _JWT_SECRET_RE.subn("[REDACTED_JWT]", cleaned)
    redactions += n_jwt
    cleaned, n_kv = _CREDENTIAL_KV_RE.subn(r"\1\2[REDACTED]", cleaned)
    redactions += n_kv
    cleaned, n_email = _EMAIL_RE.subn("[REDACTED_EMAIL]", cleaned)
    redactions += n_email
    cleaned, n_url = _URL_RE.subn("[REDACTED_URL]", cleaned)
    redactions += n_url
    cleaned, n_phone = _PHONE_RE.subn("[REDACTED_PHONE]", cleaned)
    redactions += n_phone
    cleaned, n_tok = _LONG_TOKEN_RE.subn("[REDACTED_TOKEN]", cleaned)
    redactions += n_tok
    return cleaned, redactions


def export_uid_scoped_sdk_logs(
    *,
    serial: str,
    package: str,
    output_dir: Path,
    expected_uid: int | None = None,
    since_threadtime: str | None = None,
    max_lines: int = DEFAULT_MAX_LOG_LINES,
    max_bytes: int = DEFAULT_MAX_LOG_BYTES,
    require_non_empty: bool = True,
    required_tags: Sequence[str] = (),
    run_id: str | None = None,
    session_id: str | None = None,
    case_pin: str | None = None,
    app_pin: str | None = None,
    lease_id: str | None = None,
    issue_id: str | None = None,
    device_id: str | None = None,
    lease_run_id: str | None = None,
    require_lease_handoff: bool = True,
    timeout_seconds: float = DEFAULT_LOGCAT_TIMEOUT_SECONDS,
    binding: RunDeviceBinding | None = None,
    transport: Any | None = None,
    lock: Any | None = None,
) -> dict[str, Any]:
    """Export bounded, app-UID-scoped ``logcat`` entries with verified package-to-UID binding."""
    out_dir = Path(output_dir)
    artifact_names = (
        "sdk_logs.json",
        "sdk_logs.json.sha256",
        "sdk_logs.txt",
        "sdk_logs.txt.sha256",
        "run_outcome.json",
    )
    _clear_stale_artifacts(out_dir, artifact_names)

    clean_serial = _validate_serial(serial)
    clean_package = _validate_package(package)
    clean_timeout = _validate_timeout(timeout_seconds)
    effective_run_id, effective_session_id = _resolve_ids(run_id, session_id)
    if not require_lease_handoff:
        raise SetupEvidenceConfigError("require_lease_handoff must be True for sdk-logs.")
    if type(max_lines) is not int or not (_MIN_LOG_LINES <= max_lines <= _MAX_LOG_LINES):
        raise SetupEvidenceConfigError(
            f"max_lines must be an integer between {_MIN_LOG_LINES} and {_MAX_LOG_LINES}."
        )
    if type(max_bytes) is not int or not (_MIN_LOG_BYTES <= max_bytes <= _MAX_LOG_BYTES):
        raise SetupEvidenceConfigError(
            f"max_bytes must be an integer between {_MIN_LOG_BYTES} and {_MAX_LOG_BYTES}."
        )
    if expected_uid is not None and (type(expected_uid) is not int or expected_uid < MIN_APP_UID):
        raise SetupEvidenceConfigError(f"expected_uid must be an integer >= {MIN_APP_UID}.")
    if since_threadtime is not None and not _THREADTIME_STAMP_RE.fullmatch(since_threadtime):
        raise SetupEvidenceConfigError(
            "since_threadtime must match exact 'MM-DD HH:MM:SS.mmm' format."
        )
    clean_tags: list[str] = []
    for tag in required_tags:
        if not isinstance(tag, str) or tag.strip() not in APPROVED_SDK_LOG_TAGS:
            raise SetupEvidenceConfigError(
                f"Unapproved required logcat tag {tag!r}; tag must belong to APPROVED_SDK_LOG_TAGS."
            )
        clean_tags.append(tag.strip())

    handoff_meta = validate_run_lease_handoff(
        serial=clean_serial,
        require_lease_handoff=True,
        expected_lease_id=lease_id,
        expected_issue_id=issue_id,
        expected_device_id=device_id,
        expected_lease_run_id=lease_run_id,
    )

    active_transport = transport if transport is not None else EndpointTransport.current()
    endpoint = active_transport.endpoint
    if binding is not None:
        try:
            binding.require_selection(AdbTarget(endpoint, clean_serial, endpoint.host_id))
        except ValueError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

    active_lock = (
        lock
        if lock is not None
        else DeviceExecutionLock(
            clean_serial,
            description=f"sdk-logs: {clean_package}",
            session_id=effective_session_id,
            ingress="cli",
            lock_scope=endpoint.identity,
        )
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    restricted: device_policy.RestrictedDevice | None = None
    lock_acquired = False
    succeeded = False

    try:
        try:
            active_lock.acquire(
                blocking=False,
                admission_timeout=MANAGED_AVD_ADMISSION_TIMEOUT_SECONDS,
            )
            lock_acquired = True
        except DeviceBusyError as exc:
            raise SetupEvidenceAuthorizationError(str(exc)) from exc

        try:
            restricted = device_policy.activate_for_run(
                active_transport, clean_serial, run_id=effective_run_id
            )
            if restricted is not None:
                restricted.bind_package(clean_package)
        except (OSError, ValueError) as exc:
            raise SetupEvidenceAuthorizationError(
                f"Could not evaluate device policy: {exc}"
            ) from exc

        # 1. Resolve package -> exact single application UID >= 10000
        host_started_utc = datetime.now(UTC).isoformat()
        pkg_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=["-s", clean_serial, "shell", "dumpsys", "package", clean_package],
            timeout_seconds=min(clean_timeout, 30.0),
        )
        parsed_pkg = _parse_dumpsys_package(_decode_stream(pkg_done.stdout), clean_package)
        if not parsed_pkg["found"] or len(parsed_pkg["uids"]) != 1:
            raise SetupEvidenceAuthorizationError(
                f"Could not resolve a single unambiguous UID for package '{clean_package}'."
            )
        resolved_uid = parsed_pkg["uids"][0]
        if resolved_uid < MIN_APP_UID:
            raise SetupEvidenceAuthorizationError(
                f"Refusing non-application UID {resolved_uid} (< {MIN_APP_UID}) for '{clean_package}'."
            )
        if expected_uid is not None and resolved_uid != expected_uid:
            raise SetupEvidenceAuthorizationError(
                f"Resolved UID {resolved_uid} for '{clean_package}' mismatches expected UID {expected_uid}."
            )

        # 2. Fixed supported UID-scoped logcat invocation (never raw or unscoped)
        logcat_argv = ["-s", clean_serial, *FIXED_LOGCAT_SUBCOMMAND, str(resolved_uid)]
        log_done = _leased_transport_run(
            transport=active_transport,
            lock=active_lock,
            handoff_active=True,
            argv=logcat_argv,
            timeout_seconds=clean_timeout,
        )
        host_completed_utc = datetime.now(UTC).isoformat()
        if log_done.returncode != 0:
            raise SetupEvidenceAuthorizationError(
                f"UID-scoped logcat failed with exit code {log_done.returncode}."
            )

        raw_stdout = _decode_stream(log_done.stdout)
        env_secret_set = {
            os.getenv(LEASE_HANDOFF_ENV, "").strip(),
            os.getenv("MULTICA_RUN_BINDING_ID", "").strip(),
        }
        for env_key, env_val in os.environ.items():
            stripped_val = env_val.strip()
            if len(stripped_val) >= 6 and any(
                marker in env_key.upper()
                for marker in (
                    "SECRET",
                    "TOKEN",
                    "PASSWORD",
                    "PASSWD",
                    "API_KEY",
                    "HANDOFF",
                    "BINDING",
                )
            ):
                env_secret_set.add(stripped_val)
        env_secrets = sorted(s for s in env_secret_set if s)

        total_entries_seen = 0
        filtered_before_since = 0
        banner_count = 0
        redacted_count = 0
        truncated_by_lines = False
        truncated_by_bytes = False
        retained_lines: list[str] = []
        retained_bytes = 0
        observed_tags: set[str] = set()
        first_ts: str | None = None
        last_ts: str | None = None

        for raw_line in raw_stdout.splitlines():
            if not raw_line.strip():
                continue
            if _LOGCAT_BANNER_RE.match(raw_line):
                banner_count += 1
                continue
            match = _THREADTIME_LINE_RE.match(raw_line)
            if match is None:
                raise SetupEvidenceAuthorizationError(
                    "Malformed non-threadtime output returned by logcat."
                )
            ts_str, _pid, _tid, _lvl, raw_tag, _msg = match.groups()
            total_entries_seen += 1
            if since_threadtime is not None and ts_str < since_threadtime:
                filtered_before_since += 1
                continue
            safe_tag, _ = _sanitize_log_tag(raw_tag, env_secrets)
            scrubbed_line, n_red = _scrub_secret_tokens(raw_line, env_secrets)
            encoded_len = len((scrubbed_line + "\n").encode("utf-8"))
            if len(retained_lines) >= max_lines:
                truncated_by_lines = True
                break
            if retained_bytes + encoded_len > max_bytes:
                truncated_by_bytes = True
                break
            retained_lines.append(scrubbed_line)
            retained_bytes += encoded_len
            redacted_count += n_red
            observed_tags.add(safe_tag)
            if first_ts is None:
                first_ts = ts_str
            last_ts = ts_str

        rendered_logs = ("\n".join(retained_lines) + "\n") if retained_lines else ""
        log_sha256 = hashlib.sha256(rendered_logs.encode("utf-8")).hexdigest()
        log_file_path = out_dir / "sdk_logs.txt"
        _atomic_write_text(log_file_path, rendered_logs)
        _atomic_write_text(Path(f"{log_file_path}.sha256"), f"{log_sha256}  {log_file_path.name}\n")

        assertions: list[dict[str, Any]] = [
            {
                "kind": "assert",
                "item_text": f"Package '{clean_package}' bound to verified application UID {resolved_uid}",
                "status": "passed",
                "evidence": f"resolved_uid={resolved_uid} (>= {MIN_APP_UID})",
            }
        ]
        if require_non_empty:
            non_empty_ok = len(retained_lines) > 0
            assertions.append(
                {
                    "kind": "assert",
                    "item_text": "UID-scoped SDK log export contains >= 1 threadtime entry",
                    "status": "passed" if non_empty_ok else "failed",
                    "evidence": f"retained_entries={len(retained_lines)}",
                }
            )
        for req_tag in clean_tags:
            tag_ok = req_tag in observed_tags
            assertions.append(
                {
                    "kind": "assert",
                    "item_text": f"Required SDK log tag '{req_tag}' observed in UID-scoped export",
                    "status": "passed" if tag_ok else "failed",
                    "evidence": f"tag_present={tag_ok}",
                }
            )

        summary_status, test_summary = _build_test_summary(assertions)
        report: dict[str, Any] = {
            "schema_version": SDK_LOGS_SCHEMA_VERSION,
            "operation": "uid_scoped_sdk_log_export",
            "recorded_at_utc": host_completed_utc,
            "run_id": effective_run_id,
            "session_id": effective_session_id,
            "serial": clean_serial,
            "endpoint_identity": endpoint.identity,
            "package": clean_package,
            "resolved_uid": resolved_uid,
            "lease_binding": handoff_meta,
            "pins": {
                "runner_version": __version__,
                "runner_sha": _resolve_runner_sha(),
                "case_pin": case_pin,
                "app_pin": app_pin,
            },
            "source_scope": {
                "buffers": ["main", "crash"],
                "format": "threadtime",
                "fixed_subcommand": [*FIXED_LOGCAT_SUBCOMMAND, str(resolved_uid)],
                "uid_bound_package": clean_package,
                "uid": resolved_uid,
            },
            "time_scope": {
                "host_started_at_utc": host_started_utc,
                "host_completed_at_utc": host_completed_utc,
                "since_threadtime": since_threadtime,
                "first_entry_threadtime": first_ts,
                "last_entry_threadtime": last_ts,
            },
            "bounds": {
                "max_lines": max_lines,
                "max_bytes": max_bytes,
                "truncated_by_lines": truncated_by_lines,
                "truncated_by_bytes": truncated_by_bytes,
            },
            "export": {
                "log_path": log_file_path.name,
                "log_sha256": log_sha256,
                "byte_count": len(rendered_logs.encode("utf-8")),
                "redacted_tokens_count": redacted_count,
            },
            "privacy_contract": {
                "mode": "metadata_and_allowlisted_event_class_only",
                "retains_raw_message_bodies": False,
                "tag_allowlist_enforced": True,
                "tag_allowlist_mode": "fixed_approved_sdk_tags",
            },
            "sdk_network_parity_limit": SDK_NETWORK_PARITY_LIMIT,
            "summary": {
                "status": summary_status,
                "total_entries_seen": total_entries_seen,
                "filtered_before_since": filtered_before_since,
                "retained_entries": len(retained_lines),
                "banner_lines": banner_count,
                "observed_tags": sorted(observed_tags),
            },
            "assertions": assertions,
            "test_summary": test_summary,
        }
        report["report_sha256"] = _canonical_report_sha256(report)
        report_path = out_dir / "sdk_logs.json"
        _atomic_write_json_with_sidecar(report_path, report)

        run_outcome = {
            "task_status": test_summary["task_status"],
            "tests": {k: v for k, v in test_summary.items() if k != "task_status"},
            "sdk_logs": {
                "schema_version": SDK_LOGS_SCHEMA_VERSION,
                "report_path": report_path.name,
                "report_sha256": report["report_sha256"],
                "log_path": log_file_path.name,
                "log_sha256": log_sha256,
                "serial": clean_serial,
                "package": clean_package,
                "resolved_uid": resolved_uid,
                "summary": report["summary"],
            },
        }
        _atomic_write_json_with_sidecar(
            out_dir / "run_outcome.json", run_outcome, write_sidecar=False
        )
        succeeded = True
        return {
            "report_path": str(report_path),
            "report_sha256": report["report_sha256"],
            "log_path": str(log_file_path),
            "log_sha256": log_sha256,
            "report": report,
            "test_summary": test_summary,
        }
    finally:
        cleanup_error: (
            OSError | subprocess.SubprocessError | device_policy.DevicePolicyDenied | None
        ) = None
        try:
            device_policy.finish_run(restricted, receipt_dir=out_dir)
        except (OSError, subprocess.SubprocessError, device_policy.DevicePolicyDenied) as exc:
            cleanup_error = exc
        finally:
            if lock_acquired:
                active_lock.release()
        if not succeeded or cleanup_error is not None:
            _clear_stale_artifacts(out_dir, artifact_names)
        if cleanup_error is not None:
            raise cleanup_error


def verify_sdk_logs_report(
    report_path: str | Path,
    *,
    serial: str,
    package: str,
    run_id: str,
    require_non_empty: bool = True,
) -> dict[str, Any]:
    """Fail-closed verify a persisted ``sdk_logs.json`` receipt and its ``sdk_logs.txt`` payload."""
    path = Path(report_path)
    report = _load_and_verify_common_report(
        path,
        expected_schema=SDK_LOGS_SCHEMA_VERSION,
        expected_operation="uid_scoped_sdk_log_export",
        serial=serial,
        package=package,
        run_id=run_id,
    )
    if report.get("summary", {}).get("status") != "passed":
        raise ValueError(
            "SDK logs report summary status is not 'passed' (failed or zero retained entries)."
        )
    uid = report.get("resolved_uid")
    if type(uid) is not int or uid < MIN_APP_UID:
        raise ValueError("SDK logs report lacks a valid application UID.")
    export = report.get("export")
    if not isinstance(export, dict):
        raise ValueError("SDK logs report missing export block.")
    log_file = path.parent / str(export.get("log_path", ""))
    if not log_file.is_file():
        raise ValueError(f"Exported SDK log file missing: {log_file}")
    actual_sha, actual_size = _sha256_file(log_file)
    if actual_sha != export.get("log_sha256") or actual_size != export.get("byte_count"):
        raise ValueError("Exported SDK log file SHA-256 or byte size mismatch.")
    if require_non_empty and (
        report.get("summary", {}).get("retained_entries", 0) <= 0 or actual_size <= 0
    ):
        raise ValueError("Exported SDK log file contains zero retained entries.")
    privacy = report.get("privacy_contract")
    if (
        not isinstance(privacy, dict)
        or privacy.get("retains_raw_message_bodies") is not False
        or privacy.get("tag_allowlist_mode") != "fixed_approved_sdk_tags"
    ):
        raise ValueError(
            "SDK logs report lacks privacy_contract.retains_raw_message_bodies=false or fixed_approved_sdk_tags."
        )
    allowed_exported_tags = APPROVED_SDK_LOG_TAGS | {"REDACTED_TAG"}
    observed_list = report.get("summary", {}).get("observed_tags")
    if not isinstance(observed_list, list) or any(
        not isinstance(t, str) or t not in allowed_exported_tags for t in observed_list
    ):
        raise ValueError("SDK logs report observed_tags contains an unapproved tag.")
    for exported_line in log_file.read_text(encoding="utf-8").splitlines():
        if not exported_line.strip():
            continue
        parsed_line = _EXPORTED_REDACTED_LINE_RE.fullmatch(exported_line)
        if parsed_line is None or parsed_line.group(5) not in allowed_exported_tags:
            raise ValueError(
                "Exported SDK log file violates privacy contract (unredacted message body or unapproved tag)."
            )
    return report


def _load_and_verify_common_report(
    report_path: str | Path,
    *,
    expected_schema: str,
    expected_operation: str,
    serial: str,
    package: str,
    run_id: str,
) -> dict[str, Any]:
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("Verification requires a non-empty serial.")
    if not isinstance(package, str) or not package.strip():
        raise ValueError("Verification requires a non-empty package.")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Verification requires a non-empty run_id.")

    path = Path(report_path)
    if not path.is_file():
        raise ValueError(f"Report missing or unreadable: {path}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Report unreadable: {exc}") from exc

    if not isinstance(report, dict):
        raise ValueError("Report must be a JSON object.")
    if report.get("schema_version") != expected_schema:
        raise ValueError(f"Unexpected schema_version: {report.get('schema_version')!r}")
    if report.get("operation") != expected_operation:
        raise ValueError(f"Unexpected operation: {report.get('operation')!r}")

    recorded_sha = report.get("report_sha256")
    expected_sha = _canonical_report_sha256(report)
    if not isinstance(recorded_sha, str) or recorded_sha != expected_sha:
        raise ValueError("Report sha256 integrity mismatch.")

    if report.get("serial") != serial.strip():
        raise ValueError(
            f"Report serial mismatch: expected {serial.strip()!r}, got {report.get('serial')!r}"
        )
    if report.get("package") != package.strip():
        raise ValueError(
            f"Report package mismatch: expected {package.strip()!r}, got {report.get('package')!r}"
        )
    if report.get("run_id") != run_id.strip():
        raise ValueError(
            f"Report run_id mismatch: expected {run_id.strip()!r}, got {report.get('run_id')!r}"
        )
    return report
