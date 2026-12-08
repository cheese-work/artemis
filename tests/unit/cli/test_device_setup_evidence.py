"""Host-only unit tests for lease-bound APK setup, identity, diagnostics, SDK logs, and UI lease handoff (CHE-11783).

Uses injected EndpointTransport / DeviceExecutionLock / broker RPC test doubles and the
repository's local signed fixture APKs on the host. Zero real device commands run here;
every physical phone measurement and APK installation remains NOT-RUN.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click import unstyle
from typer.testing import CliRunner

from artemis.interfaces.cli.assertion_exit import (
    EXIT_ASSERTION_FAIL,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    native_assertion_exit_code,
)
from artemis.interfaces.cli.commands import run as run_module
from artemis.interfaces.cli.main import app
from artemis.runtime import device_policy
from artemis.runtime.adb_endpoint import AdbEndpoint, AdbTarget
from artemis.runtime.device_lock import DeviceBusyError
from artemis.runtime.device_setup_evidence import (
    APK_IDENTITY_SCHEMA_VERSION,
    APK_INSTALL_SCHEMA_VERSION,
    APPROVED_SDK_LOG_TAGS,
    DEVICE_DIAGNOSTICS_SCHEMA_VERSION,
    DLP1_JOURNAL_SOURCE_REVISION,
    FIXED_LOGCAT_SUBCOMMAND,
    PRE_MUTATION_JOURNAL_SCHEMA_VERSION,
    SDK_LOGS_SCHEMA_VERSION,
    SetupEvidenceAuthorizationError,
    SetupEvidenceConfigError,
    _resolve_android_build_tool,
    _sanitize_log_tag,
    _scrub_secret_tokens,
    collect_device_diagnostics,
    export_uid_scoped_sdk_logs,
    inspect_installed_apk_identity,
    install_apk_leased,
    validate_run_lease_handoff,
    verify_apk_identity_report,
    verify_apk_install_report,
    verify_device_diagnostics_report,
    verify_sdk_logs_report,
)
from artemis.runtime.endpoint_transport import EndpointTransport
from artemis.runtime.run_device_binding import RunDeviceBinding

from tests.unit.cli.test_run_command_gate1 import _fake_llm_config

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_APK = REPO_ROOT / "packages" / "smartqa-fixture" / "smartqa-fixture.apk"
ESCAPE_APK = REPO_ROOT / "packages" / "smartqa-fixture" / "smartqa-fixture-escape.apk"
FIXTURE_PACKAGE = "com.cheese.smartqa.fixture"
FIXTURE_SIGNER_SHA256 = "7b76b9a7d018130d9c6b752edab40c6cde27b15199853e954e3f7a0ae42b9dc4"
FIXTURE_APK_SHA256 = hashlib.sha256(FIXTURE_APK.read_bytes()).hexdigest()
ESCAPE_APK_SHA256 = hashlib.sha256(ESCAPE_APK.read_bytes()).hexdigest()

SERIAL = "2285349f38057ece"
RESTRICTED_SERIAL = "500c592"
LEASE_ID = "lease-che11783-0001"
DEVICE_ID = "rig-phone-a"
ISSUE_ID = "CHE-11395"
LEASE_RUN_ID = "01a25467-8612-7307-ae07-5e0bc63f988b"
AGENT_ID = "33efc356-df6f-4068-b8f7-6cc385099018"
SECRET_BINDING_TOKEN = "secret-binding-token-do-not-leak-9f8e7d6c5b4a"


def _install_hermetic_android_build_tool_stubs(bin_dir: Path) -> tuple[Path, Path]:
    """Create SHA-256-verifying, ZIP-validating aapt2/apksigner stubs for SDK-less CI containers."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    aapt2_stub = bin_dir / "aapt2"
    apksigner_stub = bin_dir / "apksigner"

    badging_map = {
        FIXTURE_APK_SHA256: (
            "package: name='com.cheese.smartqa.fixture' versionCode='1' versionName='1.0' "
            "platformBuildVersionName='17' platformBuildVersionCode='37' compileSdkVersion='37' "
            "compileSdkVersionCodename='17'\n"
            "minSdkVersion:'24'\n"
            "targetSdkVersion:'35'\n"
            "application: label='SmartQA fixture' icon=''\n"
            "launchable-activity: name='com.cheese.smartqa.fixture.MainActivity'  label='' icon=''\n"
            "supports-any-density: 'true'\n"
        ),
        ESCAPE_APK_SHA256: (
            "package: name='com.cheese.smartqa.fixture.escape' versionCode='1' versionName='1.0' "
            "platformBuildVersionName='17' platformBuildVersionCode='37' compileSdkVersion='37' "
            "compileSdkVersionCodename='17'\n"
            "minSdkVersion:'24'\n"
            "targetSdkVersion:'35'\n"
            "application: label='SmartQA fixture escape' icon=''\n"
            "supports-any-density: 'true'\n"
        ),
    }
    apksigner_stdout = (
        "Verifies\n"
        "Verified using v1 scheme (JAR signing): false\n"
        "Verified using v2 scheme (APK Signature Scheme v2): true\n"
        "Verified using v3 scheme (APK Signature Scheme v3): true\n"
        "Verified using v3.1 scheme (APK Signature Scheme v3.1): false\n"
        "Verified using v4 scheme (APK Signature Scheme v4): false\n"
        "Verified for SourceStamp: false\n"
        "Number of signers: 1\n"
        "Signer #1 certificate DN: CN=Android Debug, O=Android, C=US\n"
        f"Signer #1 certificate SHA-256 digest: {FIXTURE_SIGNER_SHA256}\n"
        "Signer #1 key algorithm: RSA\n"
        "Signer #1 key size (bits): 2048\n"
    )
    signer_map = {
        FIXTURE_APK_SHA256: apksigner_stdout,
        ESCAPE_APK_SHA256: apksigner_stdout,
    }

    aapt2_stub.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, pathlib, sys, zipfile\n"
        f"BADGING = {json.dumps(badging_map)}\n"
        "if len(sys.argv) != 4 or sys.argv[1:3] != ['dump', 'badging']:\n"
        "    sys.exit(2)\n"
        "p = pathlib.Path(sys.argv[3])\n"
        "if not p.is_file() or not zipfile.is_zipfile(p):\n"
        "    sys.exit(1)\n"
        "digest = hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "out = BADGING.get(digest)\n"
        "if out is None:\n"
        "    sys.exit(1)\n"
        "sys.stdout.write(out)\n",
        encoding="utf-8",
    )
    aapt2_stub.chmod(0o755)

    apksigner_stub.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, pathlib, sys, zipfile\n"
        f"SIGNERS = {json.dumps(signer_map)}\n"
        "if len(sys.argv) != 5 or sys.argv[1:4] != ['verify', '--verbose', '--print-certs']:\n"
        "    sys.exit(2)\n"
        "p = pathlib.Path(sys.argv[4])\n"
        "if not p.is_file() or not zipfile.is_zipfile(p):\n"
        "    sys.exit(1)\n"
        "digest = hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "out = SIGNERS.get(digest)\n"
        "if out is None:\n"
        "    sys.exit(1)\n"
        "sys.stdout.write(out)\n",
        encoding="utf-8",
    )
    apksigner_stub.chmod(0o755)
    return aapt2_stub, apksigner_stub


@pytest.fixture(scope="session")
def _hermetic_android_build_tool_paths(tmp_path_factory) -> tuple[Path, Path]:
    return _install_hermetic_android_build_tool_stubs(
        tmp_path_factory.mktemp("hermetic-android-build-tools")
    )


@pytest.fixture(autouse=True)
def _ensure_android_build_tools_for_ci_containers(monkeypatch, _hermetic_android_build_tool_paths):
    """Use real host Android SDK build-tools when installed; fall back to hermetic stubs in CI."""
    aapt2_stub, apksigner_stub = _hermetic_android_build_tool_paths
    try:
        _resolve_android_build_tool("aapt2", "ARTEMIS_AAPT2_PATH")
    except SetupEvidenceAuthorizationError:
        monkeypatch.setenv("ARTEMIS_AAPT2_PATH", str(aapt2_stub))
    try:
        _resolve_android_build_tool("apksigner", "ARTEMIS_APKSIGNER_PATH")
    except SetupEvidenceAuthorizationError:
        monkeypatch.setenv("ARTEMIS_APKSIGNER_PATH", str(apksigner_stub))


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["adb"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class _PullResponder:
    """Writes ``source_bytes`` to the pull destination argument and returns a CompletedProcess."""

    def __init__(
        self, source_bytes: bytes, *, returncode: int = 0, stdout: str = "1 file pulled.\n"
    ):
        self.source_bytes = source_bytes
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, arguments: list[str]) -> subprocess.CompletedProcess:
        assert arguments[2] == "pull"
        dest = Path(arguments[4])
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.returncode == 0:
            dest.write_bytes(self.source_bytes)
        return _completed(self.stdout, "", self.returncode)


class _FakeTransport:
    """In-memory EndpointTransport double that enforces device_policy.authorize."""

    def __init__(
        self,
        responses: list[subprocess.CompletedProcess | Exception | Any],
    ) -> None:
        self.endpoint = AdbEndpoint.local()
        self._responses = list(responses)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(self, arguments, **kwargs) -> subprocess.CompletedProcess:
        device_policy.authorize(arguments)
        argv = list(arguments)
        self.calls.append((argv, dict(kwargs)))
        if not self._responses:
            raise AssertionError(f"Unexpected extra transport.run call: {argv}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(argv)
        return item


def _fake_lock(
    *, acquire_error: Exception | None = None, handoff_results: list[bool] | None = None
):
    lock = MagicMock()
    lock.acquire = MagicMock(side_effect=acquire_error)
    lock.release = MagicMock()
    if handoff_results is None:
        lock.validate_handoff = MagicMock(return_value=True)
    else:
        lock.validate_handoff = MagicMock(side_effect=list(handoff_results))
    return lock


def _seed_lease_env(monkeypatch, tmp_path: Path, **handoff_overrides: Any) -> dict[str, Any]:
    socket_path = tmp_path / "secret-broker-dir" / "broker.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.write_text("", encoding="utf-8")
    guard_path = tmp_path / "secret-broker-dir" / "claims.guard"
    guard_path.write_text("", encoding="utf-8")
    db_path = tmp_path / "secret-broker-dir" / "leases.sqlite3"
    db_path.write_text("", encoding="utf-8")
    control_sock = tmp_path / "secret-broker-dir" / "control.sock"
    control_sock.write_text("", encoding="utf-8")

    handoff = {
        "socket": str(socket_path),
        "lease_id": LEASE_ID,
        "device_id": DEVICE_ID,
        "issue_id": ISSUE_ID,
        "generation": 7,
        "phase": "work",
    }
    handoff.update(handoff_overrides)
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", json.dumps(handoff))
    monkeypatch.setenv("MULTICA_AGENT_ID", AGENT_ID)
    monkeypatch.setenv("MULTICA_TASK_ID", LEASE_RUN_ID)
    monkeypatch.setenv("MULTICA_RUN_BINDING_ID", SECRET_BINDING_TOKEN)
    monkeypatch.setenv("ARTEMIS_DEVICE_ADMISSION_GUARD", str(guard_path))
    monkeypatch.setenv("ARTEMIS_DEVICE_CLAIMS_DB", str(db_path))
    monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET", str(control_sock))
    monkeypatch.delenv("ARTEMIS_CHAT_SESSION_ID", raising=False)
    monkeypatch.delenv("ARTEMIS_CLOUD_MODE", raising=False)
    return handoff


def _dumpsys_package_output(
    package: str = FIXTURE_PACKAGE,
    *,
    version_code: int = 1,
    version_name: str = "1.0",
    uid: int = 10247,
    compiler_filter: str = "speed-profile",
    compilation_reason: str = "install",
    primary_abi: str = "arm64-v8a",
) -> str:
    return (
        "Activity Resolver Table:\n"
        "Packages:\n"
        f"  Package [{package}] (deadbeef):\n"
        f"    userId={uid}\n"
        f"    primaryCpuAbi={primary_abi}\n"
        f"    versionCode={version_code} minSdk=24 targetSdk=35\n"
        f"    versionName={version_name}\n"
        "    signatures=PackageSignatures{12345 [abcd]}\n"
        "\n"
        "Dexopt state:\n"
        f"  [{package}]\n"
        "    path: /data/app/~~abc123==/com.cheese.smartqa.fixture-xyz==/base.apk\n"
        f"      arm64: [status={compiler_filter}] [reason={compilation_reason}]\n"
    )


def _assert_no_secret_leak(directory: Path) -> None:
    for file_path in directory.rglob("*"):
        if not file_path.is_file():
            continue
        content = file_path.read_text(encoding="utf-8", errors="replace")
        assert SECRET_BINDING_TOKEN not in content, f"Secret binding leaked in {file_path}"
        assert "secret-broker-dir" not in content, f"Broker socket/db path leaked in {file_path}"


# ---------------------------------------------------------------------------
# 1. Lease handoff & restricted-device fail-closed gates (all operations)
# ---------------------------------------------------------------------------


def test_missing_or_mismatched_lease_handoff_fails_before_device_use(tmp_path, monkeypatch):
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    transport = _FakeTransport([])
    lock = _fake_lock()

    with pytest.raises(SetupEvidenceAuthorizationError, match="ARTEMIS_DEVICE_LEASE_HANDOFF"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "install",
            run_id="run-1",
            transport=transport,
            lock=lock,
        )
    assert transport.calls == []
    lock.acquire.assert_not_called()

    # Mismatched lease_id / issue_id / device_id / lease_run_id fail closed before lock/ADB
    _seed_lease_env(monkeypatch, tmp_path)
    for bad_kwargs in (
        {"lease_id": "foreign-lease"},
        {"issue_id": "CHE-99999"},
        {"device_id": "other-phone"},
        {"lease_run_id": "foreign-run"},
    ):
        with pytest.raises(SetupEvidenceAuthorizationError):
            inspect_installed_apk_identity(
                serial=SERIAL,
                package=FIXTURE_PACKAGE,
                apk_path=FIXTURE_APK,
                output_dir=tmp_path / "id",
                run_id="run-1",
                transport=transport,
                lock=lock,
                **bad_kwargs,
            )
    assert transport.calls == []
    lock.acquire.assert_not_called()

    # RunDeviceBinding serial mismatch fails closed before lock/ADB
    binding = RunDeviceBinding(AdbTarget(AdbEndpoint.local(), "other-serial", None))
    with pytest.raises(SetupEvidenceAuthorizationError):
        collect_device_diagnostics(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "diag",
            run_id="run-1",
            binding=binding,
            transport=transport,
            lock=lock,
        )
    assert transport.calls == []
    lock.acquire.assert_not_called()


def test_restricted_phone_500c592_rejected_with_and_without_policy_env_and_allowlist_unchanged(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)

    # 1. Even with ARTEMIS_DEVICE_POLICY unset, 500c592 is hard-excluded before any ADB call.
    monkeypatch.delenv(device_policy.ENV_DEVICE_POLICY, raising=False)
    transport = _FakeTransport([])
    lock = _fake_lock()
    for call in (
        lambda: install_apk_leased(
            serial=RESTRICTED_SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "inst-off",
            run_id="r1",
            transport=transport,
            lock=lock,
        ),
        lambda: inspect_installed_apk_identity(
            serial=RESTRICTED_SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            output_dir=tmp_path / "id-off",
            run_id="r1",
            transport=transport,
            lock=lock,
        ),
        lambda: collect_device_diagnostics(
            serial=RESTRICTED_SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "diag-off",
            run_id="r1",
            transport=transport,
            lock=lock,
        ),
        lambda: export_uid_scoped_sdk_logs(
            serial=RESTRICTED_SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "logs-off",
            run_id="r1",
            transport=transport,
            lock=lock,
        ),
    ):
        with pytest.raises(SetupEvidenceAuthorizationError, match="500c592|restricted|policy"):
            call()
    assert transport.calls == []

    # 2. With ARTEMIS_DEVICE_POLICY=1 on another restricted serial, device_policy denies
    # pm path / dumpsys package / getprop without any allowlist widening and writes command_receipt.json.
    monkeypatch.setenv(device_policy.ENV_DEVICE_POLICY, "1")
    monkeypatch.setenv(device_policy.ENV_RESTRICTED_SERIALS, "guest-restricted-99")
    try:
        out_dir = tmp_path / "restricted-policy-on"
        with pytest.raises(SetupEvidenceAuthorizationError, match="device_policy_denied"):
            inspect_installed_apk_identity(
                serial="guest-restricted-99",
                package=FIXTURE_PACKAGE,
                apk_path=FIXTURE_APK,
                output_dir=out_dir,
                run_id="run-guest",
                transport=transport,
                lock=_fake_lock(),
            )
        assert transport.calls == []
        assert (out_dir / "command_receipt.json").is_file()
    finally:
        device_policy.reset()


@pytest.mark.parametrize(
    ("bad_serial", "bad_pkg"),
    [
        ("", FIXTURE_PACKAGE),
        ("-s injected", FIXTURE_PACKAGE),
        ("serial;id", FIXTURE_PACKAGE),
        (SERIAL, "notapackage"),
        (SERIAL, "com.evil;rm -rf /"),
        (SERIAL, "com.evil\nid"),
    ],
)
def test_shell_injection_and_malformed_identifiers_rejected_before_device_use(
    tmp_path, monkeypatch, bad_serial, bad_pkg
):
    _seed_lease_env(monkeypatch, tmp_path)
    transport = _FakeTransport([])
    with pytest.raises(SetupEvidenceConfigError):
        collect_device_diagnostics(
            serial=bad_serial,
            package=bad_pkg,
            output_dir=tmp_path,
            run_id="run-bad",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []


# ---------------------------------------------------------------------------
# 2. Deliverable 1: Standalone lease-bound APK install/update + DLP-1 journal
# ---------------------------------------------------------------------------


def _nondestructive_broker_rpc(
    recorded_calls: list[tuple[str, dict[str, Any]]] | None = None,
):
    def _rpc(sock: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
        if recorded_calls is not None:
            recorded_calls.append((str(sock), payload))
        assert payload["op"] == "record-change"
        change = payload["args"]["change"]
        assert change["kind"] == "app_preserve"
        assert change["allowed_remove"] is False, (
            "Destructive allowed_remove=True must never be sent"
        )
        return {"recorded": True}

    return _rpc


def test_apk_install_data_preserving_update_happy_path_and_journal_contract(tmp_path, monkeypatch):
    _seed_lease_env(monkeypatch, tmp_path)
    control_sock = tmp_path / "secret-broker-dir" / "control.sock"
    rpc_calls: list[tuple[str, dict[str, Any]]] = []
    device_apk_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/base.apk"
    transport = _FakeTransport(
        [
            # Pre-install check: already installed versionCode=1 -> in-place update preserving data
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
            # Data-preserving install -r (no pm clear, no -d, no -g, no uninstall)
            _completed("Performing Streamed Install\nSuccess\n"),
            # Post-install identity readback
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
            _PullResponder(FIXTURE_APK.read_bytes()),
        ]
    )
    lock = _fake_lock()
    out_dir = tmp_path / "install-ok"

    outcome = install_apk_leased(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        expected_version_code=1,
        expected_version_name="1.0",
        output_dir=out_dir,
        run_id="che11395-install-1",
        case_pin="sha256:" + "a" * 64,
        app_pin=FIXTURE_APK_SHA256,
        lease_id=LEASE_ID,
        issue_id=ISSUE_ID,
        device_id=DEVICE_ID,
        control_socket=control_sock,
        rpc_fn=_nondestructive_broker_rpc(rpc_calls),
        transport=transport,
        lock=lock,
    )

    assert native_assertion_exit_code(outcome) == EXIT_PASS
    assert len(rpc_calls) == 1
    assert rpc_calls[0][1] == {
        "op": "record-change",
        "args": {
            "lease_id": LEASE_ID,
            "principal": AGENT_ID,
            "run_id": LEASE_RUN_ID,
            "change": {
                "kind": "app_preserve",
                "device_id": DEVICE_ID,
                "package": FIXTURE_PACKAGE,
                "was_installed": True,
                "before_version_code": 1,
                "target_version_code": 1,
                "target_sha256": FIXTURE_APK_SHA256,
                "allowed_remove": False,
            },
        },
    }
    install_calls = [argv for argv, _ in transport.calls if "install" in argv]
    assert install_calls == [["-s", SERIAL, "install", "-r", str(FIXTURE_APK.resolve())]]
    assert not any("clear" in argv or "uninstall" in argv for argv, _ in transport.calls)

    journal_path = out_dir / "pre_mutation_journal.json"
    assert journal_path.is_file()
    assert (out_dir / "pre_mutation_journal.json.sha256").is_file()
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["schema_version"] == PRE_MUTATION_JOURNAL_SCHEMA_VERSION
    assert journal["dlp1_source_revision"] == DLP1_JOURNAL_SOURCE_REVISION
    assert journal["lease_binding"]["lease_id"] == LEASE_ID
    assert journal["lease_binding"]["issue_id"] == ISSUE_ID
    assert journal["lease_binding"]["device_id"] == DEVICE_ID
    assert journal["lease_binding"]["lease_run_id"] == LEASE_RUN_ID
    assert journal["pre_state"]["was_installed"] is True
    assert journal["pre_state"]["version_code"] == 1
    assert journal["install_semantics"]["clear_data"] is False
    assert journal["install_semantics"]["allow_downgrade"] is False
    assert journal["install_semantics"]["uninstall_on_signature_mismatch"] is False
    assert journal["install_semantics"]["grant_runtime_permissions"] is False
    assert journal["broker_record_change"]["mode"] == "preserve-data"
    assert journal["broker_record_change"]["broker_rpc_sent"] is True
    assert journal["broker_record_change"]["broker_recorded"] is True
    assert journal["broker_record_change"]["change"]["allowed_remove"] is False

    report_path = Path(outcome["report_path"])
    report = verify_apk_install_report(
        report_path,
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        run_id="che11395-install-1",
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
    )
    assert report["schema_version"] == APK_INSTALL_SCHEMA_VERSION
    assert report["summary"]["status"] == "passed"
    assert report["post_install_identity"]["pulled_base_sha256"] == FIXTURE_APK_SHA256
    _assert_no_secret_leak(out_dir)


def test_apk_install_fails_closed_before_install_when_nondestructive_dlp1_record_cannot_be_made(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)
    control_sock = tmp_path / "leader" / "control.sock"
    control_sock.parent.mkdir(parents=True, exist_ok=True)
    control_sock.write_text("", encoding="utf-8")

    # 1. Missing control socket -> fails closed before install -r (no local journal substitute!)
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET", raising=False)
    t_no_sock = _FakeTransport([_completed("")])
    with pytest.raises(SetupEvidenceAuthorizationError, match="control socket|record-change"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "no-sock",
            run_id="no-sock-1",
            transport=t_no_sock,
            lock=_fake_lock(),
        )
    assert not any("install" in argv for argv, _ in t_no_sock.calls)
    assert not (tmp_path / "no-sock" / "pre_mutation_journal.json").exists()
    assert not (tmp_path / "no-sock" / "apk_install.json").exists()

    # 2. Pre-app_preserve DLP-1 3db7d90b78ddca84de5b2f043f96d278e1289ef4 broker rejection
    # (recovery.py:55/64 accepted only {"setting", "app", "home"} -> invalid_change on
    # app_preserve, and cleanup_forbidden on app with allowed_remove=False):
    # MUST fail closed before install -r, never retry with allowed_remove=True, and write no receipt!
    observed_changes: list[dict[str, Any]] = []

    def pinned_dlp1_rpc(_sock, payload):
        change = payload["args"]["change"]
        observed_changes.append(dict(change))
        if change.get("kind") not in {"setting", "app", "home"}:
            return {"code": "invalid_change"}
        if change.get("kind") == "app" and (
            change.get("installed_by_run") is not True or change.get("allowed_remove") is not True
        ):
            return {"code": "cleanup_forbidden"}
        return {"recorded": True}

    t_pinned = _FakeTransport([_completed("")])
    with pytest.raises(
        SetupEvidenceAuthorizationError,
        match="invalid_change|cleanup_forbidden|non-destructive|record-change",
    ):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "pinned-refused",
            run_id="pinned-refused-1",
            control_socket=control_sock,
            rpc_fn=pinned_dlp1_rpc,
            transport=t_pinned,
            lock=_fake_lock(),
        )
    assert len(observed_changes) == 1
    assert observed_changes[0]["allowed_remove"] is False
    assert not any("install" in argv for argv, _ in t_pinned.calls)
    assert not (tmp_path / "pinned-refused" / "pre_mutation_journal.json").exists()
    assert not (tmp_path / "pinned-refused" / "apk_install.json").exists()

    # 3. Unreachable socket (OSError) -> fails closed before install -r
    def broken_rpc(_sock, _payload):
        raise OSError("control socket connection refused")

    t_err = _FakeTransport([_completed("")])
    with pytest.raises(SetupEvidenceAuthorizationError, match="control socket|record-change"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "broken-sock",
            run_id="broken-1",
            control_socket=control_sock,
            rpc_fn=broken_rpc,
            transport=t_err,
            lock=_fake_lock(),
        )
    assert not any("install" in argv for argv, _ in t_err.calls)

    # 4. CLI offers no destructive uninstall-if-fresh / --broker-cleanup option
    cli_res = CliRunner().invoke(
        app,
        [
            "apk-install",
            "-s",
            SERIAL,
            "-a",
            FIXTURE_PACKAGE,
            "--apk-path",
            str(FIXTURE_APK),
            "--expected-apk-sha256",
            FIXTURE_APK_SHA256,
            "--expected-signer-sha256",
            FIXTURE_SIGNER_SHA256,
            "--broker-cleanup",
            "uninstall-if-fresh",
        ],
    )
    assert cli_res.exit_code != 0


def test_apk_install_end_to_end_with_real_dlp1_broker_control_server_execution_lock_and_owned_recovery(
    tmp_path, monkeypatch
):
    """Real end-to-end integration across BrokerServer + ControlServer + DeviceExecutionLock + OwnedRecovery."""
    import sqlite3
    import sys
    import threading
    import time

    runtime_test_dir = str(REPO_ROOT / "tests" / "unit" / "runtime")
    dlp1_dir = str(REPO_ROOT / "tools" / "device-lease")
    for entry in (dlp1_dir, runtime_test_dir):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    from daemon import BrokerServer, ControlServer
    from owned_recovery import OwnedRecovery
    from test_device_lease_physical import PhysicalTransferTests

    case = PhysicalTransferTests("test_sdk_lock_under_the_physical_lease_and_fencing")
    case.setUp()
    holder_server = None
    ctrl_server = None
    try:
        recovery_adb_calls: list[list[str]] = []

        def fake_recovery_adb(_group, _device_id, args, _left):
            recovery_adb_calls.append(list(args))
            if args[:4] == ["shell", "pm", "list", "packages"]:
                return f"package:{FIXTURE_PACKAGE}\n"
            if args[:3] == ["shell", "am", "force-stop"]:
                return ""
            if args[:3] == ["shell", "dumpsys", "package"]:
                return _dumpsys_package_output(version_code=1, version_name="1.0")
            raise AssertionError(f"Unexpected OwnedRecovery adb command: {args}")

        owned_rec = OwnedRecovery(case.path, registry=case.registry)
        case.broker.recovery_io = owned_rec
        case.broker.recovery_owner = "ops-fixture"
        case.broker.ops_issue = "CHE-ops"

        holder_server = BrokerServer(Path(case.temp.name) / "holder.sock", case.broker)
        ctrl_dir = Path(case.temp.name) / "ctrl"
        ctrl_dir.mkdir(mode=0o700)
        ctrl_server = ControlServer(ctrl_dir / "control.sock", case.broker)

        t_holder = threading.Thread(
            target=holder_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        t_ctrl = threading.Thread(
            target=ctrl_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        t_holder.start()
        t_ctrl.start()

        group = case.transfer()
        handoff = {
            "socket": str(holder_server.socket_path),
            "lease_id": group["lease_id"],
            "device_id": "a",
            "issue_id": "CHE-fixture",
            "generation": 7,
            "phase": "work",
        }
        monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_HANDOFF", json.dumps(handoff))
        monkeypatch.setenv("ARTEMIS_DEVICE_ADMISSION_GUARD", str(case.guard.path))
        monkeypatch.setenv("ARTEMIS_DEVICE_CLAIMS_DB", str(case.path))
        monkeypatch.setenv("ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET", str(ctrl_server.socket_path))
        monkeypatch.setenv("MULTICA_AGENT_ID", "agent")
        monkeypatch.setenv("MULTICA_TASK_ID", "run-1")
        monkeypatch.setenv("MULTICA_RUN_BINDING_ID", case.binding_id)
        monkeypatch.delenv("ARTEMIS_CHAT_SESSION_ID", raising=False)
        monkeypatch.delenv("ARTEMIS_CLOUD_MODE", raising=False)

        device_apk_path = "/data/app/~~real==/com.cheese.smartqa.fixture-1==/base.apk"
        transport = _FakeTransport(
            [
                _completed(f"package:{device_apk_path}\n"),
                _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
                _completed("Performing Streamed Install\nSuccess\n"),
                _completed(f"package:{device_apk_path}\n"),
                _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
                _PullResponder(FIXTURE_APK.read_bytes()),
            ]
        )

        with patch("artemis.runtime.device_lock.get_temp_dir", return_value=case.locks):
            outcome = install_apk_leased(
                serial="usb-a",
                package=FIXTURE_PACKAGE,
                apk_path=FIXTURE_APK,
                expected_apk_sha256=FIXTURE_APK_SHA256,
                expected_signer_sha256=FIXTURE_SIGNER_SHA256,
                expected_version_code=1,
                expected_version_name="1.0",
                output_dir=tmp_path / "real-broker-e2e",
                run_id="real-e2e-run",
                transport=transport,
            )

        assert native_assertion_exit_code(outcome) == EXIT_PASS
        verify_apk_install_report(
            outcome["report_path"],
            serial="usb-a",
            package=FIXTURE_PACKAGE,
            run_id="real-e2e-run",
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        )

        with sqlite3.connect(case.path) as conn:
            recorded_changes = [
                json.loads(r[0])
                for r in conn.execute(
                    "SELECT change FROM broker_changes WHERE lease_id=? ORDER BY seq",
                    (group["lease_id"],),
                ).fetchall()
            ]
        app_preserve_rows = [c for c in recorded_changes if c["kind"] == "app_preserve"]
        assert app_preserve_rows == [
            {
                "kind": "app_preserve",
                "device_id": "a",
                "package": FIXTURE_PACKAGE,
                "was_installed": True,
                "before_version_code": 1,
                "target_version_code": 1,
                "target_sha256": FIXTURE_APK_SHA256,
                "allowed_remove": False,
            }
        ]

        from device_lease.transport import rpc

        def fence_current_test_process(grp, *, timeout):
            assert timeout > 0
            owned_rec._fenced.add(grp["lease_id"])
            return True

        with (
            patch.object(owned_rec, "fence", side_effect=fence_current_test_process),
            patch.object(owned_rec, "_adb", side_effect=fake_recovery_adb),
        ):
            rel = rpc(
                holder_server.socket_path,
                {
                    "op": "release",
                    "args": {
                        "lease_id": group["lease_id"],
                        "principal": "agent",
                        "run_id": "run-1",
                    },
                },
            )
            assert rel["state"] == "fencing"
            deadline = time.monotonic() + 2.0
            status_resp = rel
            while time.monotonic() < deadline:
                status_resp = rpc(
                    holder_server.socket_path,
                    {
                        "op": "status",
                        "args": {
                            "lease_id": group["lease_id"],
                            "principal": "agent",
                            "run_id": "run-1",
                        },
                    },
                )
                if status_resp.get("state") in {"verifying", "quarantine"}:
                    break
                time.sleep(0.01)

        assert status_resp["state"] == "verifying"
        assert not any("uninstall" in c or "clear" in c for c in recovery_adb_calls)
        assert ["shell", "am", "force-stop", FIXTURE_PACKAGE] in recovery_adb_calls

        verify_req = {
            "op": "verify-release",
            "args": {
                "lease_id": group["lease_id"],
                "verifier": case.broker.leader_id,
                "evidence": "app_preserve post-run check passed",
                "passed": True,
            },
        }
        assert rpc(ctrl_server.socket_path, verify_req)["code"] == "execution_lock_busy"
        with patch("broker.process_identity", side_effect=ProcessLookupError):
            verified = rpc(ctrl_server.socket_path, verify_req)
        assert verified["state"] == "released"
    finally:
        if ctrl_server is not None:
            ctrl_server.shutdown()
            ctrl_server.server_close()
        if holder_server is not None:
            holder_server.shutdown()
            holder_server.server_close()
        case.doCleanups()


def test_apk_install_rejects_bad_hash_signer_package_downgrade_failed_install_and_post_mismatch(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)
    transport = _FakeTransport([])

    # Wrong APK SHA-256 -> fails before device use
    with pytest.raises(SetupEvidenceAuthorizationError, match="sha256|digest"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256="0" * 64,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "bad-hash",
            run_id="r-hash",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    # Wrong signer SHA-256 -> fails before device use
    with pytest.raises(SetupEvidenceAuthorizationError, match="signer"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256="f" * 64,
            output_dir=tmp_path / "bad-signer",
            run_id="r-sig",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    # Wrong package name vs APK manifest -> fails before device use
    with pytest.raises(SetupEvidenceAuthorizationError, match="package"):
        install_apk_leased(
            serial=SERIAL,
            package="com.other.package.name",
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "bad-pkg",
            run_id="r-pkg",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    # Downgrade (device has versionCode=5, candidate APK is versionCode=1) -> fails before install -r!
    device_apk_path = "/data/app/~~v5==/com.cheese.smartqa.fixture-1==/base.apk"
    transport_downgrade = _FakeTransport(
        [
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=5, version_name="5.0")),
        ]
    )
    with pytest.raises(SetupEvidenceAuthorizationError, match="downgrade"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "downgrade",
            run_id="r-down",
            transport=transport_downgrade,
            lock=_fake_lock(),
        )
    assert not any("install" in argv for argv, _ in transport_downgrade.calls)

    # Install Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE] with exit 0 cannot claim success and never uninstalls!
    transport_fail_install = _FakeTransport(
        [
            _completed(""),
            _completed(
                "Performing Streamed Install\nadb: failed to install: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]\n",
                returncode=0,
            ),
        ]
    )
    out_fail = install_apk_leased(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        output_dir=tmp_path / "install-fail",
        run_id="r-inst-fail",
        control_socket=tmp_path / "secret-broker-dir" / "control.sock",
        rpc_fn=_nondestructive_broker_rpc(),
        transport=transport_fail_install,
        lock=_fake_lock(),
    )
    assert out_fail["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(out_fail) == EXIT_ASSERTION_FAIL
    assert not any("uninstall" in argv for argv, _ in transport_fail_install.calls)

    # Post-install identity mismatch (device returns ESCAPE_APK bytes instead of FIXTURE_APK) cannot claim success!
    transport_mismatch = _FakeTransport(
        [
            _completed(""),
            _completed("Performing Streamed Install\nSuccess\n"),
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
            _PullResponder(ESCAPE_APK.read_bytes()),
        ]
    )
    out_mismatch = install_apk_leased(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        output_dir=tmp_path / "post-mismatch",
        run_id="r-mismatch",
        control_socket=tmp_path / "secret-broker-dir" / "control.sock",
        rpc_fn=_nondestructive_broker_rpc(),
        transport=transport_mismatch,
        lock=_fake_lock(),
    )
    assert out_mismatch["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(out_mismatch) == EXIT_ASSERTION_FAIL


def test_mid_operation_revocation_prevents_next_device_command_everywhere(tmp_path, monkeypatch):
    _seed_lease_env(monkeypatch, tmp_path)
    device_apk_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/base.apk"

    # 1. apk-install: revoked after pm path -> dumpsys and install -r NEVER run
    t_install = _FakeTransport([_completed(f"package:{device_apk_path}\n")])
    lock_install = _fake_lock(handoff_results=[True, False])
    with pytest.raises(SetupEvidenceAuthorizationError, match="no longer admitted"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "rev-install",
            run_id="rev-1",
            transport=t_install,
            lock=lock_install,
        )
    assert len(t_install.calls) == 1
    assert not (tmp_path / "rev-install" / "apk_install.json").exists()
    lock_install.release.assert_called_once()

    # 2. apk-identity: revoked after dumpsys -> pull NEVER runs
    t_id = _FakeTransport(
        [
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output()),
        ]
    )
    lock_id = _fake_lock(handoff_results=[True, True, False])
    with pytest.raises(SetupEvidenceAuthorizationError, match="no longer admitted"):
        inspect_installed_apk_identity(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            output_dir=tmp_path / "rev-id",
            run_id="rev-2",
            transport=t_id,
            lock=lock_id,
        )
    assert len(t_id.calls) == 2
    assert not any("pull" in argv for argv, _ in t_id.calls)
    assert not (tmp_path / "rev-id" / "apk_identity.json").exists()

    # 3. device-diagnostics: revoked after 2nd probe -> remaining probes NEVER run
    t_diag = _FakeTransport([_completed("Xiaomi\n"), _completed("Redmi\n")])
    lock_diag = _fake_lock(handoff_results=[True, True, False])
    with pytest.raises(SetupEvidenceAuthorizationError, match="no longer admitted"):
        collect_device_diagnostics(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "rev-diag",
            run_id="rev-3",
            transport=t_diag,
            lock=lock_diag,
        )
    assert len(t_diag.calls) == 2
    assert not (tmp_path / "rev-diag" / "device_diagnostics.json").exists()

    # 4. sdk-logs: revoked after UID resolution -> logcat NEVER runs
    t_logs = _FakeTransport([_completed(_dumpsys_package_output(uid=10247))])
    lock_logs = _fake_lock(handoff_results=[True, False])
    with pytest.raises(SetupEvidenceAuthorizationError, match="no longer admitted"):
        export_uid_scoped_sdk_logs(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "rev-logs",
            run_id="rev-4",
            transport=t_logs,
            lock=lock_logs,
        )
    assert len(t_logs.calls) == 1
    assert not any("logcat" in argv for argv, _ in t_logs.calls)
    assert not (tmp_path / "rev-logs" / "sdk_logs.json").exists()


# ---------------------------------------------------------------------------
# 3. Deliverable 2: Installed-APK identity (pull + hash + apksigner + split handling)
# ---------------------------------------------------------------------------


def test_apk_identity_verifies_pulled_bytes_and_rejects_unexpected_splits_or_app_pin_only(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)
    base_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/base.apk"
    split_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/split_config.arm64_v8a.apk"

    # --app-pin alone without --apk-path or --expected-apk-sha256 MUST fail closed
    # (never infer installed identity from --app-pin metadata!)
    with pytest.raises(SetupEvidenceConfigError, match="apk-path|expected-apk-sha256"):
        inspect_installed_apk_identity(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            app_pin=FIXTURE_APK_SHA256,
            output_dir=tmp_path / "app-pin-only",
            run_id="r-pin-only",
            transport=_FakeTransport([]),
            lock=_fake_lock(),
        )

    # Happy path: pulls base.apk, hashes bytes, runs host apksigner + aapt2, retains receipts
    t_ok = _FakeTransport(
        [
            _completed(f"package:{base_path}\n"),
            _completed(_dumpsys_package_output()),
            _PullResponder(FIXTURE_APK.read_bytes()),
        ]
    )
    out_ok = inspect_installed_apk_identity(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        output_dir=tmp_path / "id-ok",
        run_id="r-id-ok",
        app_pin="ignored-metadata-pin",
        transport=t_ok,
        lock=_fake_lock(),
    )
    assert native_assertion_exit_code(out_ok) == EXIT_PASS
    assert (tmp_path / "id-ok" / "apksigner_receipt.json").is_file()
    verified = verify_apk_identity_report(
        out_ok["report_path"],
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        run_id="r-id-ok",
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
    )
    assert verified["schema_version"] == APK_IDENTITY_SCHEMA_VERSION
    assert verified["installed"]["apk_count"] == 1
    assert verified["installed"]["base_sha256"] == FIXTURE_APK_SHA256
    assert verified["installed"]["signer_sha256s"] == [FIXTURE_SIGNER_SHA256]
    _assert_no_secret_leak(tmp_path / "id-ok")

    # Unexpected split APK on device when only single base APK was pinned -> fails clearly!
    t_splits = _FakeTransport(
        [
            _completed(f"package:{base_path}\npackage:{split_path}\n"),
            _completed(_dumpsys_package_output()),
            _PullResponder(FIXTURE_APK.read_bytes()),
            _PullResponder(FIXTURE_APK.read_bytes()),
        ]
    )
    out_splits = inspect_installed_apk_identity(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        output_dir=tmp_path / "id-splits",
        run_id="r-id-splits",
        transport=t_splits,
        lock=_fake_lock(),
    )
    assert out_splits["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(out_splits) == EXIT_ASSERTION_FAIL
    assert any(
        "split" in item["item_text"].lower() or "split" in item["evidence"].lower()
        for item in out_splits["report"]["test_summary"]["failed_items"]
    )

    # Unsafe pm path traversal -> fails closed before pull!
    t_unsafe = _FakeTransport([_completed("package:/data/app/../../etc/passwd.apk\n")])
    with pytest.raises(SetupEvidenceAuthorizationError, match="pm path|unsafe|invalid"):
        inspect_installed_apk_identity(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            output_dir=tmp_path / "id-unsafe",
            run_id="r-id-unsafe",
            transport=t_unsafe,
            lock=_fake_lock(),
        )
    assert len(t_unsafe.calls) == 1


# ---------------------------------------------------------------------------
# 4. Deliverable 3: Bounded read-only device & ART/dexopt diagnostics
# ---------------------------------------------------------------------------


def _diagnostics_transport_responses(
    *,
    sdk_output: str = "35\n",
    governor_rc: int = 0,
    governor_out: str = "schedutil\n",
    thermal_out: str = "IsStatusOverride: false\nThermal Status: 1\n",
    dumpsys_pkg_out: str | None = None,
) -> list[subprocess.CompletedProcess]:
    return [
        _completed("Google\n"),  # ro.product.manufacturer
        _completed("google\n"),  # ro.product.brand
        _completed("Pixel 7\n"),  # ro.product.model
        _completed("panther\n"),  # ro.product.device
        _completed("cheetah\n"),  # ro.hardware
        _completed("\n"),  # ro.soc.model -> empty -> truthful unavailable!
        _completed(sdk_output),  # ro.build.version.sdk
        _completed("15\n"),  # ro.build.version.release
        _completed("google/panther/panther:15/AP3A/12345:user/release-keys\n"),  # fingerprint
        _completed("arm64-v8a\n"),  # ro.product.cpu.abi
        _completed("arm64-v8a,armeabi-v7a,armeabi\n"),  # ro.product.cpu.abilist
        _completed("en-US\n"),  # persist.sys.locale
        _completed("en-US\n"),  # ro.product.locale
        _completed(
            "MemTotal:        7794216 kB\nMemFree:          412300 kB\n"
            "MemAvailable:    3812400 kB\nSwapTotal:       4194300 kB\nSwapFree:        3900100 kB\n"
        ),  # /proc/meminfo
        _completed("0-7\n"),  # /sys/devices/system/cpu/present
        _completed(governor_out, "Permission denied\n" if governor_rc else "", governor_rc),
        _completed(
            "Current Battery Service state:\n  AC powered: false\n  USB powered: true\n"
            "  Wireless powered: false\n  status: 2\n  level: 84\n  scale: 100\n  temperature: 305\n"
        ),  # dumpsys battery
        _completed(thermal_out),  # dumpsys thermalservice
        _completed("Physical size: 1080x2400\n"),  # wm size
        _completed("Physical density: 420\n"),  # wm density
        _completed("Power Manager State:\n  mWakefulness=Awake\n  Display Power: state=ON\n"),
        _completed("1.0\n"),  # window_animation_scale
        _completed("1.0\n"),  # transition_animation_scale
        _completed("1.0\n"),  # animator_duration_scale
        _completed(
            _dumpsys_package_output(compiler_filter="speed-profile", compilation_reason="bg-dexopt")
            if dumpsys_pkg_out is None
            else dumpsys_pkg_out
        ),
    ]


def test_device_diagnostics_read_only_truthful_unavailable_and_malformed_fails_closed(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)

    # 1. Happy path with kernel-denied scaling_governor + empty ro.soc.model reported honestly as unavailable
    t_ok = _FakeTransport(
        _diagnostics_transport_responses(governor_rc=1, governor_out="", thermal_out="")
    )
    out_ok = collect_device_diagnostics(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        output_dir=tmp_path / "diag-ok",
        run_id="r-diag-ok",
        transport=t_ok,
        lock=_fake_lock(),
    )
    assert native_assertion_exit_code(out_ok) == EXIT_PASS
    # Verify every command was strictly read-only
    for argv, _ in t_ok.calls:
        joined = " ".join(argv)
        for forbidden in ("put", "compile", "install", "uninstall", "clear", "setprop", "pm grant"):
            assert forbidden not in joined

    verified = verify_device_diagnostics_report(
        out_ok["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-diag-ok"
    )
    assert verified["schema_version"] == DEVICE_DIAGNOSTICS_SCHEMA_VERSION
    assert verified["device"]["api_level"]["value"] == 35
    assert verified["device"]["primary_abi"]["value"] == "arm64-v8a"
    assert verified["device"]["soc_model"]["status"] == "unavailable"
    assert verified["device"]["soc_model"]["value"] is None
    assert verified["cpu"]["scaling_governor"]["status"] == "unavailable"
    assert verified["cpu"]["scaling_governor"]["value"] is None
    assert verified["thermal"]["thermal_status"]["status"] == "unavailable"
    assert verified["memory"]["mem_total_kb"]["value"] == 7794216
    assert verified["battery"]["level"]["value"] == 84
    assert verified["battery"]["temperature_c"]["value"] == 30.5
    assert verified["display"]["physical_size"]["value"] == "1080x2400"
    assert verified["art_dexopt"]["compiler_filter"]["value"] == "speed-profile"
    assert verified["art_dexopt"]["compilation_reason"]["value"] == "bg-dexopt"
    _assert_no_secret_leak(tmp_path / "diag-ok")

    # 2. Malformed/empty mandatory fields (non-integer SDK API + missing package) CANNOT claim verification!
    t_bad = _FakeTransport(
        _diagnostics_transport_responses(
            sdk_output="not-an-int\n", dumpsys_pkg_out="Unable to find package\n"
        )
    )
    out_bad = collect_device_diagnostics(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        output_dir=tmp_path / "diag-bad",
        run_id="r-diag-bad",
        transport=t_bad,
        lock=_fake_lock(),
    )
    assert out_bad["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(out_bad) == EXIT_ASSERTION_FAIL


# ---------------------------------------------------------------------------
# 5. Deliverable 4: App-UID-scoped SDK log export
# ---------------------------------------------------------------------------


def test_sdk_logs_uid_scoped_bounded_redacted_and_rejects_system_or_mismatched_uid_or_empty(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)

    sample_logs = (
        "--------- beginning of main\n"
        "12-08 13:50:00.100 18421 18421 I FlutterEngine: Initializing Flutter runtime\n"
        f"12-08 13:50:00.250 18421 18445 I FirebaseApp: Device unlocked; token=Bearer supersecret12345 handoff={SECRET_BINDING_TOKEN}\n"
        "12-08 13:50:00.400 18421 18450 I MobileAds: Mobile Ads SDK initialized\n"
    )
    t_ok = _FakeTransport(
        [
            _completed(_dumpsys_package_output(uid=10247)),
            _completed(sample_logs),
        ]
    )
    out_ok = export_uid_scoped_sdk_logs(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        expected_uid=10247,
        since_threadtime="12-08 13:50:00.200",
        max_lines=10,
        max_bytes=65536,
        required_tags=("FirebaseApp", "MobileAds"),
        output_dir=tmp_path / "logs-ok",
        run_id="r-logs-ok",
        transport=t_ok,
        lock=_fake_lock(),
    )
    assert native_assertion_exit_code(out_ok) == EXIT_PASS
    assert t_ok.calls[1][0] == ["-s", SERIAL, *FIXED_LOGCAT_SUBCOMMAND, "10247"]

    verified = verify_sdk_logs_report(
        out_ok["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-logs-ok"
    )
    assert verified["schema_version"] == SDK_LOGS_SCHEMA_VERSION
    assert verified["resolved_uid"] == 10247
    assert verified["summary"]["retained_entries"] == 2
    assert verified["time_scope"]["first_entry_threadtime"] == "12-08 13:50:00.250"
    assert verified["time_scope"]["last_entry_threadtime"] == "12-08 13:50:00.400"
    assert "not standalone proof" in verified["sdk_network_parity_limit"].lower()

    log_txt = (tmp_path / "logs-ok" / "sdk_logs.txt").read_text(encoding="utf-8")
    assert "supersecret12345" not in log_txt
    assert hashlib.sha256(log_txt.encode("utf-8")).hexdigest() == verified["export"]["log_sha256"]
    _assert_no_secret_leak(tmp_path / "logs-ok")

    # System / root / shell UID (< 10000) or expected_uid mismatch MUST fail closed before logcat!
    for bad_uid, exp_uid in [(0, None), (1000, None), (2000, None), (10247, 10999)]:
        t_uid = _FakeTransport([_completed(_dumpsys_package_output(uid=bad_uid))])
        with pytest.raises(SetupEvidenceAuthorizationError, match="uid|UID"):
            export_uid_scoped_sdk_logs(
                serial=SERIAL,
                package=FIXTURE_PACKAGE,
                expected_uid=exp_uid,
                output_dir=tmp_path / f"bad-uid-{bad_uid}-{exp_uid}",
                run_id="r-bad-uid",
                transport=t_uid,
                lock=_fake_lock(),
            )
        assert len(t_uid.calls) == 1
        assert not any("logcat" in argv for argv, _ in t_uid.calls)

    # Empty logcat output cannot claim verification!
    t_empty = _FakeTransport(
        [
            _completed(_dumpsys_package_output(uid=10247)),
            _completed("--------- beginning of main\n"),
        ]
    )
    out_empty = export_uid_scoped_sdk_logs(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        output_dir=tmp_path / "logs-empty",
        run_id="r-empty",
        transport=t_empty,
        lock=_fake_lock(),
    )
    assert out_empty["report"]["summary"]["status"] == "failed"
    assert native_assertion_exit_code(out_empty) == EXIT_ASSERTION_FAIL
    with pytest.raises(ValueError, match="empty|entries|failed"):
        verify_sdk_logs_report(
            out_empty["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-empty"
        )

    # Malformed non-threadtime output fails closed!
    t_malformed = _FakeTransport(
        [
            _completed(_dumpsys_package_output(uid=10247)),
            _completed("unparsed raw garbage without threadtime columns\n"),
        ]
    )
    with pytest.raises(SetupEvidenceAuthorizationError, match="malformed|threadtime"):
        export_uid_scoped_sdk_logs(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            output_dir=tmp_path / "logs-malformed",
            run_id="r-malformed",
            transport=t_malformed,
            lock=_fake_lock(),
        )


def test_sdk_logs_privacy_contract_strips_arbitrary_bodies_personal_data_and_non_bearer_credentials(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)

    # 1. Direct tag sanitizer & scrubber checks (including reviewer's synthetic tag 'AliceSmith'
    # and unrecognized secret tags!)
    assert "FirebaseApp" in APPROVED_SDK_LOG_TAGS
    assert "AliceSmith" not in APPROVED_SDK_LOG_TAGS
    assert _sanitize_log_tag("AliceSmith", []) == ("REDACTED_TAG", True)
    assert _sanitize_log_tag("UnrecognizedSecretKey99", []) == ("REDACTED_TAG", True)
    assert _sanitize_log_tag("FirebaseApp", []) == ("FirebaseApp", False)

    terra_tag_line = "12-08 13:50:00.240 18421 18445 I AliceSmith: normal startup message"
    scrubbed_tag_line, n_tag = _scrub_secret_tokens(terra_tag_line, [])
    assert n_tag >= 2
    assert "AliceSmith" not in scrubbed_tag_line
    assert " REDACTED_TAG: [REDACTED_BODY " in scrubbed_tag_line

    terra_line = (
        "12-08 13:50:00.250 18421 18445 I AuthSdk: email=alice@example.com password=private123"
    )
    scrubbed_terra, n_terra = _scrub_secret_tokens(terra_line, [])
    assert n_terra >= 1
    assert "AuthSdk" not in scrubbed_terra
    assert "alice@example.com" not in scrubbed_terra
    assert "private123" not in scrubbed_terra
    assert "email=" not in scrubbed_terra
    assert "password=" not in scrubbed_terra
    assert "[REDACTED_BODY " in scrubbed_terra

    # Direct scrubber on non-threadtime strings also redacts personal data & non-bearer credentials
    raw_kv = (
        "login email=alice@example.com password=private123 "
        "api_key=sk_live_9876543210abcdef Authorization: Basic dXNlcjpwYXNzMTIz "
        "cookie=SID=session998877 phone=+1-555-234-5678"
    )
    scrubbed_kv, n_kv = _scrub_secret_tokens(raw_kv, [])
    assert n_kv >= 5
    for forbidden in (
        "alice@example.com",
        "private123",
        "sk_live_9876543210abcdef",
        "dXNlcjpwYXNzMTIz",
        "session998877",
        "555-234-5678",
    ):
        assert forbidden not in scrubbed_kv

    # 2. Full export_uid_scoped_sdk_logs contract: CANNOT retain arbitrary message bodies,
    # free-text personal names/addresses/phones, non-bearer credentials, or PII-tainted tags!
    sensitive_logs = (
        "--------- beginning of main\n"
        "12-08 13:50:00.240 18421 18445 I AliceSmith: personal name in logcat tag\n"
        "12-08 13:50:00.245 18421 18445 I UnrecognizedSecretKey99: opaque secret in logcat tag\n"
        "12-08 13:50:00.250 18421 18445 I AuthSdk: email=alice@example.com password=private123\n"
        "12-08 13:50:00.260 18421 18445 I BillingClient: api_key=sk_live_9876543210abcdef Authorization: Basic dXNlcjpwYXNzMTIz cookie=SID=session998877\n"
        '12-08 13:50:00.270 18421 18445 D ProfileCache: {"full_name":"Alice Nguyen","phone":"+84-912-345-678","otp":"482910"}\n'
        "12-08 13:50:00.280 18421 18445 I ChatView: Welcome back Alice Smith at 742 Evergreen Terrace with balance $4,219.55\n"
        "12-08 13:50:00.290 18421 18445 W alice@example.com: tag itself carried an email\n"
        "12-08 13:50:00.300 18421 18445 E token=topsecret99: tag itself carried a credential\n"
    )
    t_priv = _FakeTransport(
        [
            _completed(_dumpsys_package_output(uid=10247)),
            _completed(sensitive_logs),
        ]
    )
    out_priv = export_uid_scoped_sdk_logs(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        expected_uid=10247,
        output_dir=tmp_path / "logs-priv",
        run_id="r-priv",
        transport=t_priv,
        lock=_fake_lock(),
    )
    assert native_assertion_exit_code(out_priv) == EXIT_PASS
    verified_priv = verify_sdk_logs_report(
        out_priv["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-priv"
    )
    assert verified_priv["privacy_contract"]["retains_raw_message_bodies"] is False

    for file_path in (tmp_path / "logs-priv").rglob("*"):
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        for forbidden_token in (
            "AliceSmith",
            "UnrecognizedSecretKey99",
            "AuthSdk",
            "ProfileCache",
            "ChatView",
            "alice",
            "Alice",
            "example.com",
            "private123",
            "sk_live",
            "dXNlcjpwYXNzMTIz",
            "session998877",
            "Nguyen",
            "912-345-678",
            "482910",
            "Evergreen",
            "4,219.55",
            "topsecret99",
            "Welcome back",
            "tag itself",
        ):
            assert forbidden_token not in text, f"Leaked {forbidden_token!r} in {file_path.name}"

    assert set(verified_priv["summary"]["observed_tags"]) == {"BillingClient", "REDACTED_TAG"}

    exported_lines = (
        (tmp_path / "logs-priv" / "sdk_logs.txt").read_text(encoding="utf-8").splitlines()
    )
    assert len(exported_lines) == 8
    for line in exported_lines:
        assert ": [REDACTED_BODY event=" in line and line.endswith("]")

    # Unapproved --tag in required_tags is rejected before device use so unapproved tag names
    # cannot enter assertions or sdk_logs.json receipts!
    with pytest.raises(SetupEvidenceConfigError, match="approved|AliceSmith"):
        export_uid_scoped_sdk_logs(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            required_tags=("AliceSmith",),
            output_dir=tmp_path / "logs-bad-req-tag",
            run_id="r-bad-req-tag",
            transport=_FakeTransport([]),
            lock=_fake_lock(),
        )

    # 3. verify_sdk_logs_report fails closed if sdk_logs.txt is forged with an arbitrary raw body
    tampered_txt = (
        "12-08 13:50:00.250 18421 18445 I AuthSdk: email=alice@example.com password=private123\n"
    )
    (tmp_path / "logs-priv" / "sdk_logs.txt").write_text(tampered_txt, encoding="utf-8")
    tampered_report = json.loads(Path(out_priv["report_path"]).read_text(encoding="utf-8"))
    tampered_report["export"]["log_sha256"] = hashlib.sha256(
        tampered_txt.encode("utf-8")
    ).hexdigest()
    tampered_report["export"]["byte_count"] = len(tampered_txt.encode("utf-8"))
    del tampered_report["report_sha256"]
    tampered_report["report_sha256"] = hashlib.sha256(
        json.dumps(
            tampered_report, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    Path(out_priv["report_path"]).write_text(json.dumps(tampered_report), encoding="utf-8")
    with pytest.raises(ValueError, match="privacy contract|unredacted"):
        verify_sdk_logs_report(
            out_priv["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-priv"
        )

    # 4. verify_sdk_logs_report also fails closed if sdk_logs.txt or observed_tags contains an unapproved tag like AliceSmith
    tampered_tag_txt = (
        "12-08 13:50:00.250 18421 18445 I AliceSmith: "
        "[REDACTED_BODY event=unclassified detected=none]\n"
    )
    (tmp_path / "logs-priv" / "sdk_logs.txt").write_text(tampered_tag_txt, encoding="utf-8")
    tampered_report["export"]["log_sha256"] = hashlib.sha256(
        tampered_tag_txt.encode("utf-8")
    ).hexdigest()
    tampered_report["export"]["byte_count"] = len(tampered_tag_txt.encode("utf-8"))
    tampered_report.pop("report_sha256", None)
    tampered_report["report_sha256"] = hashlib.sha256(
        json.dumps(
            tampered_report, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    Path(out_priv["report_path"]).write_text(json.dumps(tampered_report), encoding="utf-8")
    with pytest.raises(ValueError, match="privacy contract|unapproved"):
        verify_sdk_logs_report(
            out_priv["report_path"], serial=SERIAL, package=FIXTURE_PACKAGE, run_id="r-priv"
        )


# ---------------------------------------------------------------------------
# 6. Deliverable 5: `artemis run --require-lease-handoff` & CLI subcommands
# ---------------------------------------------------------------------------


def test_artemis_run_require_lease_handoff_fails_closed_before_device_or_agent_use(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(run_module.settings, "GOOGLE_API_KEY", "fake-test-key")
    agent = MagicMock()
    agent.init = AsyncMock()
    agent.run_task = AsyncMock(
        return_value={
            "test_summary": {
                "task_status": "completed",
                "passed": 1,
                "failed": 0,
                "inconclusive": 0,
                "unchecked": 0,
                "retired": 0,
                "failed_items": [],
                "retired_items": [],
            }
        }
    )
    agent.clean = AsyncMock()

    # 1. Missing ARTEMIS_DEVICE_LEASE_HANDOFF -> exit 2 before display_device_status / Agent / EndpointTransport
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    with (
        patch.object(
            run_module, "initialize_llm_config", return_value=_fake_llm_config()
        ) as init_llm,
        patch.object(run_module, "Agent", return_value=agent) as agent_cls,
        patch.object(run_module, "display_device_status") as display_status,
        patch.object(EndpointTransport, "shared") as shared_transport,
    ):
        res_missing = CliRunner().invoke(
            app,
            [
                "run",
                "verify screen",
                "--standalone",
                "--profile",
                "pro",
                "--assertion-exit",
                "--require-lease-handoff",
                "-s",
                SERIAL,
                "-a",
                FIXTURE_PACKAGE,
                "--run-id",
                "run-no-lease",
            ],
        )
    assert res_missing.exit_code == EXIT_INCONCLUSIVE
    assert "ARTEMIS_ASSERTION_EXIT=2" in unstyle(res_missing.output)
    init_llm.assert_not_called()
    agent_cls.assert_not_called()
    display_status.assert_not_called()
    shared_transport.assert_not_called()

    # 2. Expired / revoked / wrong-serial broker status RPC -> exit 2 before Agent.init()
    _seed_lease_env(monkeypatch, tmp_path)
    for bad_broker_resp in (
        {"code": "lease_expired"},
        {
            "state": "fencing",
            "access_phase": "work",
            "issue_id": ISSUE_ID,
            "devices": [{"device_id": DEVICE_ID, "endpoint": SERIAL}],
        },
        {
            "state": "active",
            "access_phase": "work",
            "issue_id": ISSUE_ID,
            "devices": [{"device_id": DEVICE_ID, "endpoint": "different-serial"}],
        },
    ):
        with (
            patch(
                "artemis.runtime.device_setup_evidence.rpc",
                return_value=bad_broker_resp,
            ),
            patch.object(
                run_module, "initialize_llm_config", return_value=_fake_llm_config()
            ) as init_llm,
            patch.object(run_module, "Agent", return_value=agent) as agent_cls,
            patch.object(run_module, "display_device_status") as display_status,
        ):
            res_revoked = CliRunner().invoke(
                app,
                [
                    "run",
                    "verify screen",
                    "--standalone",
                    "--profile",
                    "pro",
                    "--assertion-exit",
                    "--require-lease-handoff",
                    "-s",
                    SERIAL,
                    "-a",
                    FIXTURE_PACKAGE,
                    "--run-id",
                    "run-revoked",
                ],
            )
        assert res_revoked.exit_code == EXIT_INCONCLUSIVE
        init_llm.assert_not_called()
        agent_cls.assert_not_called()
        display_status.assert_not_called()

    # 3. Valid active broker lease bound to exact run & serial -> succeeds and skips unguarded display_device_status!
    active_broker_resp = {
        "state": "active",
        "access_phase": "work",
        "issue_id": ISSUE_ID,
        "devices": [{"device_id": DEVICE_ID, "endpoint": SERIAL}],
    }
    with (
        patch(
            "artemis.runtime.device_setup_evidence.rpc",
            return_value=active_broker_resp,
        ),
        patch.object(run_module, "initialize_llm_config", return_value=_fake_llm_config()),
        patch.object(run_module, "Agent", return_value=agent),
        patch.object(run_module, "record_attempt_manifest"),
        patch.object(run_module, "reconcile_and_store_verdict"),
        patch.object(run_module, "display_device_status") as display_status,
    ):
        res_ok = CliRunner().invoke(
            app,
            [
                "run",
                "verify screen",
                "--standalone",
                "--profile",
                "pro",
                "--assertion-exit",
                "--require-lease-handoff",
                "-s",
                SERIAL,
                "-a",
                FIXTURE_PACKAGE,
                "--run-id",
                "run-leased-ok",
            ],
        )
    assert res_ok.exit_code == EXIT_PASS
    assert "ARTEMIS_ASSERTION_EXIT=0" in unstyle(res_ok.output)
    display_status.assert_not_called()
    agent.run_task.assert_awaited_once()


def test_cli_help_and_subcommand_invocations(tmp_path, monkeypatch):
    runner = CliRunner()
    for subcmd in ("apk-install", "apk-identity", "device-diagnostics", "sdk-logs", "run"):
        help_res = runner.invoke(app, [subcmd, "--help"], env={"COLUMNS": "140"})
        assert help_res.exit_code == 0, f"{subcmd} --help failed: {help_res.output}"
        assert "--require-lease-handoff" in unstyle(help_res.output)

    _seed_lease_env(monkeypatch, tmp_path)
    base_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/base.apk"
    t_id = _FakeTransport(
        [
            _completed(f"package:{base_path}\n"),
            _completed(_dumpsys_package_output()),
            _PullResponder(FIXTURE_APK.read_bytes()),
        ]
    )
    with (
        patch(
            "artemis.runtime.device_setup_evidence.EndpointTransport.current",
            return_value=t_id,
        ),
        patch(
            "artemis.runtime.device_setup_evidence.DeviceExecutionLock",
            return_value=_fake_lock(),
        ),
    ):
        cli_id = runner.invoke(
            app,
            [
                "apk-identity",
                "-s",
                SERIAL,
                "-a",
                FIXTURE_PACKAGE,
                "--apk-path",
                str(FIXTURE_APK),
                "--expected-apk-sha256",
                FIXTURE_APK_SHA256,
                "--expected-signer-sha256",
                FIXTURE_SIGNER_SHA256,
                "--run-id",
                "cli-id-1",
                "--require-lease-handoff",
                "-o",
                str(tmp_path / "cli-id"),
            ],
        )
    assert cli_id.exit_code == EXIT_PASS
    assert "ARTEMIS_ASSERTION_EXIT=0" in unstyle(cli_id.output)


def test_adversarial_edge_cases_hidden_packages_post_install_revocation_truncation_and_run_guards(
    tmp_path, monkeypatch
):
    _seed_lease_env(monkeypatch, tmp_path)

    # 1. Hidden system packages section must never overwrite active Packages versionCode or userId
    dumpsys_with_hidden = (
        _dumpsys_package_output(version_code=10, version_name="10.0", uid=10247)
        + "\nHidden system packages:\n"
        + f"  Package [{FIXTURE_PACKAGE}] (factory00):\n"
        + "    userId=1000\n"
        + "    versionCode=1 minSdk=24 targetSdk=35\n"
        + "    versionName=1.0\n"
    )
    t_hidden = _FakeTransport(
        [
            _completed(dumpsys_with_hidden),
            _completed(
                "12-08 13:55:00.000 111 111 I AppInit: ok 1\n12-08 13:55:00.001 111 111 I AppInit: ok 2\n12-08 13:55:00.002 111 111 I AppInit: ok 3\n"
            ),
        ]
    )
    out_trunc = export_uid_scoped_sdk_logs(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        expected_uid=10247,
        max_lines=2,
        output_dir=tmp_path / "hidden-trunc",
        run_id="r-hidden-trunc",
        transport=t_hidden,
        lock=_fake_lock(),
    )
    assert out_trunc["report"]["resolved_uid"] == 10247
    assert out_trunc["report"]["bounds"]["truncated_by_lines"] is True
    assert out_trunc["report"]["summary"]["retained_entries"] == 2

    # 2. Revocation immediately after install -r prevents post-install pm path/pull, clears report, keeps journal
    t_rev_after_inst = _FakeTransport(
        [
            _completed(""),
            _completed("Performing Streamed Install\nSuccess\n"),
        ]
    )
    # validate_handoff calls: (1) pre pm path -> True, (2) pre-mutation journal -> True,
    # (3) install -r -> True, (4) post pm path -> False!
    lock_rev = _fake_lock(handoff_results=[True, True, True, False])
    rev_dir = tmp_path / "rev-after-install"
    with pytest.raises(SetupEvidenceAuthorizationError, match="no longer admitted"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=rev_dir,
            run_id="r-rev-post",
            control_socket=tmp_path / "secret-broker-dir" / "control.sock",
            rpc_fn=_nondestructive_broker_rpc(),
            transport=t_rev_after_inst,
            lock=lock_rev,
        )
    assert len(t_rev_after_inst.calls) == 2
    assert not (rev_dir / "apk_install.json").exists()
    assert not (rev_dir / "run_outcome.json").exists()
    assert (rev_dir / "pre_mutation_journal.json").is_file()

    # 3. Reusing an output_dir after a passing run clears stale report on denied re-run
    reused_dir = tmp_path / "reused-dir"
    base_path = "/data/app/~~abc==/com.cheese.smartqa.fixture-1==/base.apk"
    inspect_installed_apk_identity(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        output_dir=reused_dir,
        run_id="r-old",
        transport=_FakeTransport(
            [
                _completed(f"package:{base_path}\n"),
                _completed(_dumpsys_package_output()),
                _PullResponder(FIXTURE_APK.read_bytes()),
            ]
        ),
        lock=_fake_lock(),
    )
    assert (reused_dir / "apk_identity.json").is_file()
    monkeypatch.delenv("ARTEMIS_DEVICE_LEASE_HANDOFF", raising=False)
    with pytest.raises(SetupEvidenceAuthorizationError):
        inspect_installed_apk_identity(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            output_dir=reused_dir,
            run_id="r-denied",
            transport=_FakeTransport([]),
            lock=_fake_lock(),
        )
    assert not (reused_dir / "apk_identity.json").exists()
    assert not (reused_dir / "run_outcome.json").exists()

    # 4. artemis run --require-lease-handoff rejects non-standalone, missing serial, and 500c592 before daemon/Agent
    _seed_lease_env(monkeypatch, tmp_path)
    runner = CliRunner()
    for bad_argv in (
        ["run", "goal", "--require-lease-handoff", "-s", SERIAL],  # missing --standalone
        ["run", "goal", "--standalone", "--require-lease-handoff"],  # missing -s
        ["run", "goal", "--standalone", "--require-lease-handoff", "-s", RESTRICTED_SERIAL],
    ):
        with (
            patch.object(run_module, "Agent") as agent_cls,
            patch.object(run_module, "display_device_status") as disp,
        ):
            res = runner.invoke(app, bad_argv)
        assert res.exit_code != 0
        agent_cls.assert_not_called()
        disp.assert_not_called()


def test_no_host_android_sdk_container_mode_and_missing_build_tools_fail_closed(
    tmp_path, monkeypatch
):
    """Reproduces X99 CI container environment where no host Android SDK build-tools exist."""
    import artemis.runtime.device_setup_evidence as dse

    _seed_lease_env(monkeypatch, tmp_path)
    for var in (
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "ARTEMIS_AAPT2_PATH",
        "ARTEMIS_APKSIGNER_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(dse.Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    monkeypatch.setattr(dse.shutil, "which", lambda _name: None)

    transport = _FakeTransport([])

    # 1. Wrong APK SHA-256 fails on digest mismatch BEFORE searching for host aapt2/apksigner
    with pytest.raises(SetupEvidenceAuthorizationError, match="sha256|digest"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256="0" * 64,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "no-sdk-bad-sha",
            run_id="r-nosdk-sha",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    # 2. Restricted phone under ARTEMIS_DEVICE_POLICY=1 still enforces device_policy_denied + receipt
    monkeypatch.setenv(device_policy.ENV_DEVICE_POLICY, "1")
    monkeypatch.setenv(device_policy.ENV_RESTRICTED_SERIALS, "guest-restricted-99")
    try:
        restricted_out = tmp_path / "no-sdk-restricted"
        with pytest.raises(SetupEvidenceAuthorizationError, match="device_policy_denied"):
            inspect_installed_apk_identity(
                serial="guest-restricted-99",
                package=FIXTURE_PACKAGE,
                apk_path=FIXTURE_APK,
                output_dir=restricted_out,
                run_id="r-nosdk-guest",
                transport=transport,
                lock=_fake_lock(),
            )
        assert transport.calls == []
        assert (restricted_out / "command_receipt.json").is_file()
    finally:
        device_policy.reset()

    # 3. Valid hash + unrestricted lease without aapt2 fails closed before any ADB call
    with pytest.raises(
        SetupEvidenceAuthorizationError,
        match="Required Android build-tools binary 'aapt2' is not installed",
    ):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=FIXTURE_APK,
            expected_apk_sha256=FIXTURE_APK_SHA256,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "no-sdk-missing-tool",
            run_id="r-nosdk-missing",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    # 4. With hermetic CI build-tool stubs active and zero host SDK, install + identity succeed
    #    and corrupt/unknown APKs still fail closed!
    aapt2_stub, apksigner_stub = _install_hermetic_android_build_tool_stubs(
        tmp_path / "ci-container-stubs"
    )
    monkeypatch.setenv("ARTEMIS_AAPT2_PATH", str(aapt2_stub))
    monkeypatch.setenv("ARTEMIS_APKSIGNER_PATH", str(apksigner_stub))

    corrupt_apk = tmp_path / "corrupt.apk"
    corrupt_apk.write_bytes(b"not-a-valid-zip-apk")
    corrupt_sha = hashlib.sha256(corrupt_apk.read_bytes()).hexdigest()
    with pytest.raises(SetupEvidenceAuthorizationError, match="aapt2"):
        install_apk_leased(
            serial=SERIAL,
            package=FIXTURE_PACKAGE,
            apk_path=corrupt_apk,
            expected_apk_sha256=corrupt_sha,
            expected_signer_sha256=FIXTURE_SIGNER_SHA256,
            output_dir=tmp_path / "no-sdk-corrupt",
            run_id="r-nosdk-corrupt",
            transport=transport,
            lock=_fake_lock(),
        )
    assert transport.calls == []

    device_apk_path = "/data/app/~~ci==/com.cheese.smartqa.fixture-1==/base.apk"
    t_ci_ok = _FakeTransport(
        [
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
            _completed("Performing Streamed Install\nSuccess\n"),
            _completed(f"package:{device_apk_path}\n"),
            _completed(_dumpsys_package_output(version_code=1, version_name="1.0")),
            _PullResponder(FIXTURE_APK.read_bytes()),
        ]
    )
    out_ci = install_apk_leased(
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        apk_path=FIXTURE_APK,
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
        output_dir=tmp_path / "no-sdk-ci-ok",
        run_id="r-nosdk-ok",
        control_socket=tmp_path / "secret-broker-dir" / "control.sock",
        rpc_fn=_nondestructive_broker_rpc(),
        transport=t_ci_ok,
        lock=_fake_lock(),
    )
    assert native_assertion_exit_code(out_ci) == EXIT_PASS
    verify_apk_install_report(
        out_ci["report_path"],
        serial=SERIAL,
        package=FIXTURE_PACKAGE,
        run_id="r-nosdk-ok",
        expected_apk_sha256=FIXTURE_APK_SHA256,
        expected_signer_sha256=FIXTURE_SIGNER_SHA256,
    )
