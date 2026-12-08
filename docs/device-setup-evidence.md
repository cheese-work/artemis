# Lease-Bound APK Setup, Evidence, and UI Handoff Contracts (CHE-11783)

Supported host runner entry points for physical-device APK setup, installed-APK identity verification, bounded read-only device/ART diagnostics, app-UID-scoped SDK log export, and fail-closed UI lease handoff enforcement.

- **Transport & policy invariants:** every device command runs through `EndpointTransport` (`-s <serial>`) under `DeviceExecutionLock`, live DLP-1 broker handoff validation (`ARTEMIS_DEVICE_LEASE_HANDOFF`), and `device_policy`. No second transport, daemon, raw-ADB wrapper, or arbitrary-command API is introduced.
- **Restricted-phone exclusion:** restricted guest phone `500c592` is unconditionally excluded across all commands (with or without `ARTEMIS_DEVICE_POLICY=1`), and `artemis/runtime/device_policy.py` restricted allowlists remain unchanged.
- **DLP-1 journal source pin:** integrated against read-only DLP-1 broker revision `3db7d90b78ddca84de5b2f043f96d278e1289ef4` (`/mnt/ssd2/artemis-device-lease/releases/3db7d90b78ddca84de5b2f043f96d278e1289ef4`).
- **No implicit authorization:** shipping or documenting these commands grants **zero** device authorization, window, or qualification. Every real device execution requires Android device squad leader (`x99-codex-sol`) scoped admission, explicit serial, two independent testcase reviews, and an active run-bound DLP-1 lease.

---

## Required Broker Lease Environment Contract

The admitted executor run receives these environment variables from the broker/launcher (never print, echo, or attach `ARTEMIS_DEVICE_LEASE_HANDOFF` or `MULTICA_RUN_BINDING_ID`):

| Variable | Purpose | Leaked to receipts? |
| --- | --- | --- |
| `ARTEMIS_DEVICE_LEASE_HANDOFF` | JSON `{socket, lease_id, device_id, issue_id, generation, phase}` | **Never** (`socket` and raw JSON stripped) |
| `MULTICA_AGENT_ID` | Bound executor agent UUID | Public `agent_id` only |
| `MULTICA_TASK_ID` | Bound executor run UUID (`lease_run_id`) | Public `lease_run_id` only |
| `MULTICA_RUN_BINDING_ID` | Managed run binding secret | **Never** |
| `ARTEMIS_DEVICE_ADMISSION_GUARD` | Shared broker `flock` guard file | **Never** |
| `ARTEMIS_DEVICE_CLAIMS_DB` | Broker `leases.sqlite3` database path | **Never** |
| `ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET` | DLP-1 control-plane socket for `apk-install` non-destructive `record-change` | **Never** |

Mid-operation lease revocation or expiry is re-checked via `DeviceExecutionLock.validate_handoff()` immediately before **every** `EndpointTransport.run` call. Revocation during step `k` aborts before step `k+1` with zero post-revocation ADB commands, clears partial outputs, releases the lock, and exits `2` (`EXIT_INCONCLUSIVE`).

---

## 1. Standalone Data-Preserving APK Install / Update (`artemis apk-install`)

Versioned schemas:
- Install report: `artemis.apk_install.v1` (`<output-dir>/apk_install.json` + `.sha256`)
- Pre-mutation journal: `artemis.pre_mutation_journal.v1` (`<output-dir>/pre_mutation_journal.json` + `.sha256`)
- Signer receipt: `<output-dir>/apksigner_receipt.json`
- Native outcome: `<output-dir>/run_outcome.json`

### Exact CLI argv (Luna-2 integration)

```bash
"$ARTEMIS" apk-install \
  --device-serial "$DEVICE_SERIAL" \
  --locked-app "$PACKAGE" \
  --apk-path "$CANDIDATE_APK" \
  --expected-apk-sha256 "$CANDIDATE_APK_SHA256" \
  --expected-signer-sha256 "$EXPECTED_SIGNER_SHA256" \
  --expected-version-code "$EXPECTED_VERSION_CODE" \
  --expected-version-name "$EXPECTED_VERSION_NAME" \
  --control-socket "$DLP1_CONTROL_SOCKET" \
  --run-id "$RUN_ID-install" \
  --case-pin "$CASE_PIN" \
  --app-pin "$CANDIDATE_APK_SHA256" \
  --require-lease-handoff \
  --assertion-exit \
  --output-dir "./artifacts/che11395/$RUN_ID/apk-install"
```

Machine-readable stdout lines:
- `ARTEMIS_APK_INSTALL_REPORT=<path>/apk_install.json`
- `ARTEMIS_APK_INSTALL_SHA256=<64-hex>`
- `ARTEMIS_PRE_MUTATION_JOURNAL=<path>/pre_mutation_journal.json`
- `ARTEMIS_ASSERTION_EXIT=<0|1|2>`

### Data-preservation, DLP-1 `record-change`, and non-destructive failure/undo obligations

1. **Pre-device host validation:** verifies candidate APK SHA-256, `aapt2 dump badging` (`package`, `versionCode`, `versionName`, `minSdk`, `targetSdk`, ABIs), and `apksigner verify --verbose --print-certs` certificate SHA-256 before touching the device.
2. **No clear, no downgrade, no uninstall, no permission grants:** executes only `["-s", "<serial>", "install", "-r", "<apk_path>"]`. Never runs `pm clear`, `-d`, `-g`, or `adb uninstall`. If the device already holds a higher `versionCode`, fails closed before mutation.
3. **DLP-1 non-destructive `app_preserve` `record-change` contract (baseline `3db7d90b78ddca84de5b2f043f96d278e1289ef4`):**
   - `tools/device-lease/recovery.py` and `tools/device-lease/owned_recovery.py` define the typed `app_preserve` change intent (`{"kind": "app_preserve", "device_id": "<device_id>", "package": "<package>", "was_installed": <bool>, "before_version_code": <int|null>, "target_version_code": <int>, "target_sha256": "<64-hex>", "allowed_remove": false}`).
   - Before any `install -r` device write, `artemis apk-install` requires `--control-socket` (or `ARTEMIS_DEVICE_LEASE_CONTROL_SOCKET`) and sends `record-change` with `kind="app_preserve"` and `allowed_remove=false` under the same `{lease_id, principal, run_id}`.
   - On lease release or expiry, `OwnedRecovery.undo` never runs `adb uninstall` or `pm clear`; it validates `pm list packages` census, quiesces the app with `am force-stop <package>`, and verifies the active `Packages:` `versionCode` matches the lease's recorded `app_preserve` chain (quarantining on missing pre-existing package or unexpected `versionCode`, and stopping at `verifying` for leader `verify_release`).
   - Against an un-repinned pre-`app_preserve` broker installation (such as read-only `/mnt/ssd2/artemis-device-lease/releases/3db7d90b78ddca84de5b2f043f96d278e1289ef4`), the broker returns `invalid_change` and `artemis apk-install` fails closed (`EXIT_INCONCLUSIVE = 2`) before any `install -r` command is sent to the device.
4. **Failure / cleanup / undo obligations (no destructive automatic recovery):**
   - If `install -r` fails (e.g., `INSTALL_FAILED_UPDATE_INCOMPATIBLE`) or post-install pulled-bytes identity mismatches: do **not** run `adb uninstall` or `pm clear`. Retain `pre_mutation_journal.json` and `apk_install.json`, release the lease normally, and report the failure to `x99-codex-sol`.
   - When rolling back an in-place same-`versionCode` update (e.g., fix back to baseline with identical `versionCode` and signer), re-run `artemis apk-install` (`-r`) with the pinned baseline APK and verify with `artemis apk-identity`. If a higher `versionCode` was installed on a profile-bearing phone, hold for leader-directed quarantine disposition rather than uninstalling app data.

---

## 2. Installed-APK Identity Verification (`artemis apk-identity`)

Versioned schema: `artemis.apk_identity.v1` (`<output-dir>/apk_identity.json` + `.sha256`, `apksigner_receipt.json`, `run_outcome.json`).

### Exact CLI argv

```bash
"$ARTEMIS" apk-identity \
  --device-serial "$DEVICE_SERIAL" \
  --locked-app "$PACKAGE" \
  --apk-path "$CANDIDATE_APK" \
  --expected-apk-sha256 "$CANDIDATE_APK_SHA256" \
  --expected-signer-sha256 "$EXPECTED_SIGNER_SHA256" \
  --run-id "$RUN_ID-identity" \
  --case-pin "$CASE_PIN" \
  --app-pin "$CANDIDATE_APK_SHA256" \
  --require-lease-handoff \
  --assertion-exit \
  --output-dir "./artifacts/che11395/$RUN_ID/apk-identity"
```

- Resolves installed APK paths via `pm path <package>`, pulls **every** installed APK over `EndpointTransport.run`, computes SHA-256 on pulled bytes, and runs host `aapt2 dump badging` and `apksigner verify --verbose --print-certs` on pulled bytes.
- Never infers installed identity from `--app-pin` metadata (`--apk-path` or `--expected-apk-sha256` is mandatory).
- **Split-APK rule:** if the device reports split APKs beyond the pinned set (when no matching `--split-apk-path` list was declared), native assertion evaluation fails clearly (`EXIT_ASSERTION_FAIL = 1`).

---

## 3. Bounded Read-Only Device & ART/Dexopt Diagnostics (`artemis device-diagnostics`)

Versioned schema: `artemis.device_diagnostics.v1` (`<output-dir>/device_diagnostics.json` + `.sha256`, `run_outcome.json`).

### Exact CLI argv

```bash
"$ARTEMIS" device-diagnostics \
  --device-serial "$DEVICE_SERIAL" \
  --locked-app "$PACKAGE" \
  --run-id "$RUN_ID-diagnostics" \
  --case-pin "$CASE_PIN" \
  --app-pin "$CANDIDATE_APK_SHA256" \
  --require-lease-handoff \
  --assertion-exit \
  --output-dir "./artifacts/che11395/$RUN_ID/device-diagnostics"
```

- Strictly read-only (`mutated_device_state: false`): collects fixed safe `getprop` keys (manufacturer, brand, model, device, hardware, SoC, API level, release, fingerprint, primary ABI, ABI list, locale tag), `/proc/meminfo` (`MemTotal`, `MemFree`, `MemAvailable`, swap), CPU core range and `cpu0` `scaling_governor`, `dumpsys battery`, `dumpsys thermalservice`, `wm size`, `wm density`, `dumpsys power` wakefulness/screen state, global animation scales, and `dumpsys package <package>` ART/dexopt `compiler_filter` and `compilation_reason`.
- Kernel-restricted or unsupported optional fields (such as `scaling_governor`, `ro.soc.model`, or `thermalservice`) are reported truthfully as `{"value": null, "status": "unavailable", "reason": "..."}`. Missing or malformed mandatory fields (`api_level`, `model`, `primary_abi`, `mem_total_kb`, or required installed `--locked-app`) fail closed (`EXIT_ASSERTION_FAIL = 1`).

---

## 4. Standalone App-UID-Scoped SDK Log Export (`artemis sdk-logs`)

Versioned schema: `artemis.sdk_logs.v1` (`<output-dir>/sdk_logs.json` + `.sha256`, `sdk_logs.txt` + `.sha256`, `run_outcome.json`).

### Exact CLI argv

```bash
"$ARTEMIS" sdk-logs \
  --device-serial "$DEVICE_SERIAL" \
  --locked-app "$PACKAGE" \
  --max-lines 5000 \
  --max-bytes 2097152 \
  --run-id "$RUN_ID-sdk-logs" \
  --case-pin "$CASE_PIN" \
  --app-pin "$CANDIDATE_APK_SHA256" \
  --require-lease-handoff \
  --assertion-exit \
  --output-dir "./artifacts/che11395/$RUN_ID/sdk-logs"
```

- Resolves `--locked-app` to a single verified application UID (`>= 10000`; root `0`, system `1000`, and shell `2000` are unconditionally refused so logs can never widen across apps or system UIDs).
- Executes fixed argv `["-s", "<serial>", "shell", "logcat", "-b", "main", "-b", "crash", "-d", "-v", "threadtime", "--uid", "<resolved_uid>"]` with bounded `--max-lines` / `--max-bytes` and optional `--since-threadtime "MM-DD HH:MM:SS.mmm"`.
- **Privacy-safe body-free and fixed-tag export contract (`privacy_contract.retains_raw_message_bodies: false`, `tag_allowlist_mode: fixed_approved_sdk_tags`):** arbitrary raw `logcat` message bodies are never retained in `sdk_logs.txt` or `sdk_logs.json`. Every retained `threadtime` entry replaces the message payload with a static allowlist token `[REDACTED_BODY event=<allowlisted_class> detected=<categories>]` and retains a tag name **only** when it belongs to `APPROVED_SDK_LOG_TAGS` (mapping every unapproved tag — including personal names such as `AliceSmith` or unrecognized secret tags — to `REDACTED_TAG` in both `sdk_logs.txt` and `observed_tags`). Unapproved `--tag` assertions are rejected before device use.
- **SDK / network parity limit:** `sdk_logs.txt` records local device `logd` ring-buffer lines for the app's UID only. Neither the presence nor the absence of a logcat message is standalone proof that an outbound backend HTTP/gRPC request succeeded or reached remote servers.

---

## 5. Fail-Closed UI Lease Handoff (`artemis run --require-lease-handoff`)

### Exact CLI argv

```bash
"$ARTEMIS" run "$(cat "$GOAL_FILE")" \
  --standalone \
  --profile pro \
  --assertion-exit \
  --require-lease-handoff \
  --device-serial "$DEVICE_SERIAL" \
  --locked-app "$PACKAGE" \
  --run-id "$RUN_ID-base" \
  --timing-report "./artifacts/che11395/$RUN_ID/base-timing/cold_start_timing.json" \
  --test-name "che11395-$RUN_ID-base-ui" \
  --traces-path "./artifacts/che11395/$RUN_ID/base-ui"
```

- Requires `--standalone` and explicit `--device-serial` (blocks daemon fallback, chat sessions, cloud mode, restricted phone `500c592`, and unleased device auto-discovery).
- Verifies `ARTEMIS_DEVICE_LEASE_HANDOFF`, `MULTICA_AGENT_ID`, `MULTICA_TASK_ID`, `MULTICA_RUN_BINDING_ID`, `ARTEMIS_DEVICE_ADMISSION_GUARD`, `ARTEMIS_DEVICE_CLAIMS_DB`, and live broker `status` (`state == "active"`, matching `issue_id`, `device_id`, and `endpoint == device_serial`) **before** any ADB status probe, LLM config load, or `Agent.init()`, exiting `2` (`EXIT_INCONCLUSIVE`) on any refusal.
