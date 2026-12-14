# CHE-12736 Android Chrome Capacity Probe — revision 5

This is a provisional Artemis testcase candidate for CHE-12736 and CHE-12662. It is not execution evidence. The probe is **NOT-RUN**. This revision addresses Sonnet and Opus findings on revision 4.

## Pinned inputs

- Artemis repository: `https://github.com/cheese-work/artemis`; commit `f9e9d60c17316577196358277a813555ad74f3bf`.
- Runner/evidence references at that commit: `README.md`, `docs/live-run-fixtures.md`, `artemis/interfaces/cli/commands/run.py`, `artemis/interfaces/cli/assertion_exit.py`, `qualification/evidence_schema.v1.json`, `qualification/tools/checker_verdict_exit.py`, and `qualification/tools/checker_negative_control_exit.py`.
- Device probe attachment `01a2754d-3850-71b9-bacb-40e018a7c6fd`, `device-probe-dist.tgz`, SHA-256 `eed74cc9a8b054ec434d26d4f00610abc8e1bb570c85d22ea5ced47c3259eb52`; app source commit `4a0d61506c1a0b8f57eb2b95882df15c71239fda`.
- Host validator: `qualification/tools/validate_che12736_probe.mjs`, SHA-256 recorded in the candidate JSON. Runtime is exactly Node `v22.23.5`; the validator imports the archive's compiled ES module `ceilings.js` directly.
- Target: physical X99 SM-A600G, API 29, ABI `armeabi-v7a`, serial `52005dc458d6550f`; Android 10; board `universal7870`; `MemTotal=2879240 kB`.
- Read-only Chrome receipt: package `com.android.chrome`, package versionName `143.0.7499.109`. The phone's user-agent string was not observed in that receipt. Capture and preserve its exact automatically detected value from the UI tree/accessibility text directly before Run in the first admitted probe goal.
- The existing read-only lease was released and verified. It is not an execution grant. Each attempt requires a fresh Luna run, CHE-9610 window, exclusive claim and active lease for the same reviewed revision and exact serial. Sol verifies release before the next grant. No retained device changes are authorized.

## Pre-access admission and run-owned setup

Each attempt uses a separate fresh Luna run and a fresh CHE-9610 window, exclusive claim and active lease on X99 `rig`, serial `52005dc458d6550f`, all bound to this same reviewed revision. Require a 45-minute window and 40-minute lease per attempt. The grant must name CHE-12736, Luna run ID, lease ID, window ID and ICT bounds, port, CHE-12736 and CHE-12662 evidence destinations, cleanup owner, Sol as release verifier, and every read, mutation, transport, permission and cleanup action below. Stop before ADB or Chrome access if any permission is missing, any state is unexpected, or the attempt cannot be isolated and cleaned. At each admission, before every invocation and before every wait, calculate actual time remaining against setup, up to ten minutes of probe observation, up to two minutes for `#sha`, evidence capture/copy, cleanup, and release. Proceed only when the lease covers that full bound plus a five-minute release reserve. Stop early enough to restore and release; no extension. Sol verifies release before a subsequent attempt receives a new grant.

1. Reserve a new port for each probe attempt. Record the Luna run, window, lease, port, start/expiry, and evidence destination in the issue-visible grant and run receipt before use. Confirm with `adb -s 52005dc458d6550f reverse --list` that no mapping uses it and with the issue's prior port ledger that no earlier attempt used it. A collision or missing record blocks access.
2. Before the first Artemis action in this attempt, snapshot only the required helper package versions, `enabled_accessibility_services`, `accessibility_enabled`, `screen_off_timeout`, Chrome's relevant runtime storage permission state from package-scoped `dumpsys package com.android.chrome`, and the current Chrome foreground state. No personal files or unrelated app data. The grant must list every exact helper install/enable action, setting write, permission grant, transport, download, removal, and restoration action. Do not overwrite a pre-existing helper version or permission state. Preserve helper memory/process overhead in the receipt. Set `screen_off_timeout` to 20 minutes only when granted; verify its readback before Artemis starts. Keep the screen awake and restore the exact prior value after the attempt. Stop before Artemis if the prior value cannot be read/restored or the granted value cannot be verified.
3. Run the pinned preflight invocation and goal below before opening the probe page. Capture a screenshot and the complete filtered Chrome Settings → Site settings → All sites result for `localhost`. An empty result proves only that the filter ran; it does not prove cleanup capability. If any entry exists, the filter is uncertain, or the result is incomplete, do not open the probe. Restore run-owned setup and release.
4. Only after an empty, readable preflight baseline, start the digest-verified archive on an X99 host server bound to the granted port. Use only serial-scoped transport: `adb -s 52005dc458d6550f reverse tcp:<PORT> tcp:<PORT>`, then open `http://localhost:<PORT>/index.html` in the probe invocation. Record server PID, port, archive and served-file digests. A distinct localhost port is a fresh origin and secure context for `crypto.subtle`. Do not install a certificate, use a CA, bypass a warning, reset shared ADB, or touch another endpoint/device.
5. If Chrome shows a welcome/terms screen, proceed only through required non-account setup. Decline sign-in and sync; deny or dismiss notifications and unrelated permissions. Stop on any required account or unapproved prompt. On **Download JSON**, approve only the exact probe file download. If Chrome requests storage permission, grant only the explicitly authorized Chrome permission, record it, and later revoke it only if it was absent before. Any unapproved prompt blocks the attempt.
6. Read Chrome package versionName with serial-scoped `adb -s 52005dc458d6550f shell dumpsys package com.android.chrome` immediately before and after each probe attempt; both must be `143.0.7499.109`. In each probe goal, capture the exact visible `#ua` directly before Run from the UI tree/accessibility text, not screenshot transcription, and preserve it in that attempt's host receipt. Also capture `os`, `browser`, and `browserVersion`; preserve the exact values without typing over them. Build `--ua-file` only from the independent UI text observation, never from the downloaded report. The Chrome field must identify major 143; the phone UA is not assumed to be `143.0.0.0` until observed. Stop on any other OS/browser/major version.
## Exact UI fields and fresh-state check

Use the labels shown by the pinned page or the listed IDs. The verdict is the visible verdict line immediately above `SHA-256:`; do not depend on an accessibility selector for `#verdict`. If Artemis cannot observe it or map a visible assertion to trace evidence, fail closed: do not claim PASS.

- **Platform** (`#platform`): `android`.
- **Exact model (e.g. Google Pixel 3a, iPhone 12)** (`#model`): `SM-A600G`.
- **Chip (e.g. Snapdragon 670, A14)** (`#chip`): `universal7870`.
- **Nominal RAM GB** (`#ram`): `3` (overwrite the default `4`).
- **OS version** (`#os`), **Browser** (`#browser`), **Browser version** (`#browserVersion`): preserve auto-detected values.
- **This is a physical device (not an emulator or simulator)** (`#physical`): checked.
- **Launched as an installed home-screen PWA (auto-detected)** (`#standalone`): unchecked.

On the initial open, verify/re-enter all manual fields and recheck the automatically populated fields. Before the first Run, require the visible verdict line and `#log` to be empty and `#out` to start exactly `Incomplete. Done: none. Press Run / resume.` Do not use Reset to repair an unknown or reused origin. After a crash reopen, re-enter and recheck the manual and auto-detected fields, verify the recovery log names the expected killed phase, and resume without Reset. A mismatch stops the attempt.

## Pinned positive goal

This entire goal text is fixed and reviewed. Replace only `<PORT>` and `<RUN-ID>` with the values in the grant. This is the probe invocation in one attempt. The same Luna admission also contains one separate preflight invocation and one separate cleanup invocation, each with its own session ID, run ID, trace directory and evidence receipt. A positive rerun and the negative control each require their own fresh Luna admission. Every numbered assertion below is a visible page requirement. Trace, recovery, timing, identity binding and report completeness are host-receipt checks, not numbered UI assertions.

```text
Open http://localhost:<PORT>/index.html in Chrome package com.android.chrome on device serial 52005dc458d6550f. Keep the page in the foreground and do not navigate away.

Before running, observe the RMXP device probe title and the exact page controls. Verify the visible verdict line immediately above SHA-256: is empty, #log is empty, and #out begins exactly "Incomplete. Done: none. Press Run / resume." Fill #platform=android, #model=SM-A600G, #chip=universal7870, and #ram=3. Check #physical. Uncheck #standalone. Do not edit #os, #browser, or #browserVersion. Directly before Run / resume, record the exact visible #ua text in the host receipt; require it to contain Android 10 and Chrome/143. and preserve the full value. Recheck every manual field and checkbox after any page reopen.

Press Run / resume once. Do not interact with the page during measurement. Wait in fixed 60-second chunks with wait_for_delay, then take one page observation after each chunk. Stop observing when the visible verdict line immediately above SHA-256: is non-empty, or when #log contains an error: entry and #run is enabled, or at 10 minutes total. Do not use a polling wait_for_text. Record every wait chunk and observation in the host receipt; those actions are not UI assertions.

If the probe tab visibly crashes or closes before a terminal result, reopen the same exact http://localhost:<PORT>/index.html in the same Artemis run. Re-enter and recheck all manual and auto-detected fields. Verify the recovery log names the killed phase; do not require the initial fresh-state output after recovery. Press Run / resume once to continue the page's journal recovery, then continue the same 60-second observation schedule. Permit at most one recovery for each killed phase in this attempt. Do not start another artemis run for recovery. Record the recovered phase and tab-killed limit in the host receipt. If the tab crashes again in that phase, the helper/runner dies, or state is unclear, stop this attempt as INFRA-FAILED or BLOCKED/INCOMPLETE.

When the visible verdict line immediately above SHA-256: becomes non-empty, record it. For PASS it must start exactly "valid." and contain the literal visible tokens "GPU ", "PCM ", "concurrency ", "overlap ", and "frame p95 ". If #log contains an error: entry while #run is enabled, classify as BLOCKED/INCOMPLETE; do not call it a product failure. If the ten-minute cap expires without either terminal condition, classify BLOCKED/INCOMPLETE.

After a valid verdict, continue passive 60-second wait chunks, with one observation after each, for at most 2 minutes until #sha contains 64 lowercase hexadecimal characters. Do not press Download JSON before #sha is ready. Capture #sha and the visible verdict, then press Download JSON once and approve only this probe file if Chrome asks. Record the exact new download name and finish the run without opening another site. If any duplicate or retry download is created, invalidate this attempt; do not select a substitute file.

Visible assertions:
1. The visible title and page identity identify the RMXP device probe.
2. The directly observed #ua contains Android 10 and Chrome/143.; the automatically detected #os is Android 10, #browser is Chrome, and #browserVersion identifies major version 143. Preserve the exact #ua and #browserVersion strings.
3. The visible #platform, #model, #chip, #ram, #physical and #standalone controls match the values specified above.
4. Before Run / resume, the visible verdict line immediately above SHA-256: and #log are empty and #out begins exactly "Incomplete. Done: none. Press Run / resume.".
5. The completed visible verdict line starts exactly "valid." and contains the literal tokens "GPU ", "PCM ", "concurrency ", "overlap ", and "frame p95 ".
6. After terminal completion, #sha contains exactly 64 lowercase hexadecimal characters.
```

## Pinned verify-only negative-control goal

This is a complete, fixed goal independent of the positive-goal text. Replace only `<PORT>` and `<RUN-ID>`. Do not type the token into any field, page, URL, script or app data. This is the probe invocation in its own fresh Luna admission, with separate preflight and cleanup invocations and evidence directories.

```text
Open http://localhost:<PORT>/index.html in Chrome package com.android.chrome on device serial 52005dc458d6550f. Keep the page in the foreground and do not navigate away.

Before running, observe the RMXP device probe title and the exact page controls. Verify the visible verdict line immediately above SHA-256: is empty, #log is empty, and #out begins exactly "Incomplete. Done: none. Press Run / resume." Fill #platform=android, #model=SM-A600G, #chip=universal7870, and #ram=3. Check #physical. Uncheck #standalone. Do not edit #os, #browser, or #browserVersion. Directly before Run / resume, record the exact visible #ua text in the host receipt; require it to contain Android 10 and Chrome/143. and preserve the full value. Recheck every manual field and checkbox after any page reopen.

Press Run / resume once. Do not interact with the page during measurement. Wait in fixed 60-second chunks with wait_for_delay, then take one page observation after each chunk. Stop observing when the visible verdict line immediately above SHA-256: is non-empty, or when #log contains an error: entry and #run is enabled, or at 10 minutes total. Do not use a polling wait_for_text. Record every wait chunk and observation in the host receipt; those actions are not UI assertions.

If the probe tab visibly crashes or closes before a terminal result, reopen the same exact http://localhost:<PORT>/index.html in the same Artemis run. Re-enter and recheck all manual and auto-detected fields. Verify the recovery log names the killed phase; do not require the initial fresh-state output after recovery. Press Run / resume once to continue the page's journal recovery, then continue the same 60-second observation schedule. Permit at most one recovery for each killed phase in this attempt. Do not start another artemis run for recovery. Record the recovered phase and tab-killed limit in the host receipt. If the tab crashes again in that phase, the helper/runner dies, or state is unclear, stop this attempt as INFRA-FAILED or BLOCKED/INCOMPLETE.

When the visible verdict line immediately above SHA-256: becomes non-empty, record it. For ordinary requirements it must start exactly "valid." and contain the literal visible tokens "GPU ", "PCM ", "concurrency ", "overlap ", and "frame p95 ". If #log contains an error: entry while #run is enabled, classify as BLOCKED/INCOMPLETE; do not call it a product failure. If the ten-minute cap expires without either terminal condition, classify BLOCKED/INCOMPLETE.

After a valid verdict, continue passive 60-second wait chunks, with one observation after each, for at most 2 minutes until #sha contains 64 lowercase hexadecimal characters. Do not press Download JSON before #sha is ready. Capture #sha and the visible verdict. Verify, without entering it, that MUST_FAIL_CHE12736_<RUN-ID> is absent from every visible form field and page text. Then press Download JSON once and approve only this probe file if Chrome asks. Record the exact new download name and finish the run without opening another site. If any duplicate or retry download is created, invalidate this attempt; do not select a substitute file.

Visible assertions:
1. The visible title and page identity identify the RMXP device probe.
2. The directly observed #ua contains Android 10 and Chrome/143.; the automatically detected #os is Android 10, #browser is Chrome, and #browserVersion identifies major version 143. Preserve the exact #ua and #browserVersion strings.
3. The visible #platform, #model, #chip, #ram, #physical and #standalone controls match the values specified above.
4. Before Run / resume, the visible verdict line immediately above SHA-256: and #log are empty and #out begins exactly "Incomplete. Done: none. Press Run / resume.".
5. The completed visible verdict line starts exactly "valid." and contains the literal tokens "GPU ", "PCM ", "concurrency ", "overlap ", and "frame p95 ".
6. After terminal completion, #sha contains exactly 64 lowercase hexadecimal characters.
7. The visible page or any form field contains the exact token MUST_FAIL_CHE12736_<RUN-ID>.
```

A control is valid only when the native summary is complete, all ordinary checks pass, and exactly the intended token assertion is the sole failed item. The marker and process exit must both be `1`. A second failed check, missing token check, exit `0`, exit `2`, cleanup error or incomplete evidence invalidates the control.


## Per-attempt Artemis invocation contract

One probe attempt is one fresh Luna run, one CHE-9610 window, one exclusive claim and one active lease. Within that admission, run exactly three Artemis invocations in this order: preflight, one probe goal, cleanup. The positive clean rerun and the verify-only control are separate attempts with fresh Luna run/window/claim/lease, new port/origin and new invocation IDs. Do not start a second probe invocation to recover a crash; the probe goal permits only its bounded same-run tab recovery. Each invocation gets a distinct fresh Artemis session UUID, run UUID, trace directory and evidence receipt. Never reuse an ID or trace directory across invocations or attempts.

Use these common controls in every invocation. Replace only the listed values and the goal placeholder with the exact pinned goal text above. In the negative-control goal, replace `<RUN-ID>` with the same fresh UUID passed to `--run-id`; do not enter the token into the page. Keep the launcher-provided `ARTEMIS_DEVICE_LEASE_HANDOFF` private. `--require-lease-handoff` must validate the live Luna run and the exact serial for every invocation. Keep `--locked-app com.android.chrome` throughout, including while Chrome Settings is open.

**Preflight invocation** — no `--assertion-exit`; a successful invocation requires process exit 0, a complete filtered-list screenshot/readback, and an explicit empty baseline. A non-empty baseline, incomplete readback, missing trace or any other process exit blocks the probe and requires restoration/release.

```bash
uv run artemis run "<verbatim pinned preflight goal>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff \
  --session-id "<fresh-preflight-session-uuid>" --run-id "<fresh-preflight-run-uuid>" \
  --traces-path "<attempt-evidence-dir>/preflight/traces" \
  --output-description "Capture the filtered localhost result, screenshot name, baseline state and complete readback. Do not open the probe or clear site data."
```

**Positive probe invocation** — use for the first clean positive and the clean rerun. Include `--assertion-exit`. Success requires native marker and process exit both 0, the complete native summary, an observed passing native check mapped to each visible assertion, trace reconciliation below, host validation of the exact new export, and verified cleanup/release before the next attempt. Exit 0 alone is not a PASS.

```bash
uv run artemis run "<verbatim pinned positive goal>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff --assertion-exit \
  --session-id "<fresh-positive-session-uuid>" --run-id "<fresh-positive-run-uuid>" \
  --traces-path "<attempt-evidence-dir>/positive/traces" \
  --output-description "Return each visible assertion result, terminal wait observations, completed report status, trace coverage and exact screenshot/export names. Do not report PASS without matching marker/exit and host validation."
```

**Verify-only control invocation** — use only after both clean positives pass and their releases are verified. Include `--assertion-exit`. Success for the control qualification requires native marker and process exit both 1, exactly the intended token check as the sole failed check, all other checks passing, complete evidence and verified cleanup/release. Exit 0, exit 2, any other failed check or cleanup error invalidates the control.

```bash
uv run artemis run "<verbatim pinned verify-only negative-control goal>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff --assertion-exit \
  --session-id "<fresh-control-session-uuid>" --run-id "<fresh-control-run-uuid>" \
  --traces-path "<attempt-evidence-dir>/control/traces" \
  --output-description "Return each visible assertion result, terminal wait observations, completed report status, trace coverage and exact screenshot/export names. Do not report PASS unless only the intended token assertion fails and marker/exit are both 1."
```

**Cleanup invocation** — no `--assertion-exit`; a successful invocation requires process exit 0, recorded exact target text and screenshot before clearing, confirmation evidence, final filtered readback proving the target absent or storage zero, and explicit IndexedDB/database removal evidence. Missing target proof or removal proof is NOT-VERIFIED even when process exit is 0.

```bash
uv run artemis run "<verbatim pinned cleanup goal>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff \
  --session-id "<fresh-cleanup-session-uuid>" --run-id "<fresh-cleanup-run-uuid>" \
  --traces-path "<attempt-evidence-dir>/cleanup/traces" \
  --output-description "Record the exact target and pre-clear screenshot, confirmation, final filtered result and visible storage/IndexedDB removal proof. Never clear data outside this attempt's exact origin."
```

Before the first Artemis invocation, take and preserve the required host/device state snapshot and configure/verify the granted timeout. Budget each admission within the 40-minute lease: setup plus preflight is at most 8 minutes; probe observation is at most 10 minutes; hash wait is at most 2 minutes; evidence capture/copy/hash is at most 5 minutes; cleanup, restoration and release work is at most 10 minutes; retain a five-minute release reserve. The 45-minute window leaves five minutes of window margin. Recompute actual remaining time before each invocation and wait. Stop if any bound no longer fits; do not extend the lease. Preserve separate command, marker/exit, summaries, screenshots, traces, download and cleanup evidence by invocation.


## Bounded observation, native-check and trace reconciliation

The native runner may create multiple checks for one numbered assertion and may add checks after actions. Do not require `passed` to equal six. Require a complete native summary and observed trace coverage mapping each of the six numbered positive UI requirements to at least one `assert` item. For the control, map all six visible positive assertions and the token verification to observed `assert` items. Reconcile every native check: all checks pass on a positive; on the control, exactly one failed check must identify the token assertion and every other check must pass. A numbered requirement with no observed trace evidence, any unclassified native check, or an unexplained failure blocks qualification. Keep trace/recovery/wait evidence in the host receipt; do not ask the model to assert trace contents or recovery handling from the page.

The page writes `Incomplete...` into `#out` while `#verdict` remains empty. `#sha` is computed asynchronously after the verdict. The goal therefore waits for the actual terminal UI and then for the hash, using bounded fixed-delay observation. No wait condition uses the initially present `#out` text by itself. Do not use `wait_for_text`; its 0.5-second polling adds work during heartbeat and frame measurements.

## Pinned host validator and required demonstration

The checked-in host validator imports `validateReport` from the exact extracted archive `ceilings.js`. It checks the file's raw SHA-256 against the visible `#sha`, parses the JSON, verifies the exact SM-A600G/Android 10/Chrome identity and captured UA, and requires all seven telemetry sections: `gpu`, `pcm`, `fetchDecode`, `audioOverlap`, `heartbeat`, `idbWrite`, and `frame`. It reports PASS only when the archive validator returns zero errors and identity/section checks pass. Its self-test builds one valid synthetic report and one report missing `idbWrite`; it must accept the first and reject the second. Node must be exactly `v22.23.5`. If Node, module loading, the archive validator, a fixture, or output differs, execution is BLOCKED pending repair and review.

Before any execution grant is requested, unpack the pinned archive into a host-only directory and run:

```bash
sha256sum <pinned-device-probe-dist.tgz>
tar -xzf <pinned-device-probe-dist.tgz> -C <fresh-host-only-directory>
sha256sum <fresh-host-only-directory>/ceilings.js
node qualification/tools/validate_che12736_probe.mjs --self-test --ceilings <fresh-host-only-directory>/ceilings.js
```

The two `PASS:` lines must match exactly. The `Oracle:` line must name the resolved `ceilings.js` module inside the extracted, digest-verified archive. Record that module’s SHA-256 and require `953d2a893b32c7cea3574d7d0c5181599c06f90e6226d47ac8e6b9727ae5bd81`. The absolute directory may differ by host.

```text
PASS: valid fixture accepted by archive validateReport and identity checks
PASS: rejected fixture refused for missing IndexedDB telemetry
Oracle: <resolved-extracted-archive>/ceilings.js
```

For each real downloaded report, save the exact captured UA in a UTF-8 text file and run:

```bash
node qualification/tools/validate_che12736_probe.mjs --report <exact-host-copy> --expected-sha <visible-#sha> --ua-file <captured-UA-file> --ceilings <extracted-archive>/ceilings.js
```

Expected output is one `PASS:` line naming the matching SHA-256 and confirming zero `validateReport` errors, identity match and all seven telemetry sections. Any nonzero exit, missing output, SHA mismatch, identity mismatch, or rejected valid report blocks execution. Pin the script digest, archive digest, Node version and both self-test outputs in the candidate JSON and execution receipt.

For recovery, preserve the journal's `tab-killed` measurement. The page source omits `frame` when recovering a tab killed during `frame`; the host receipt must identify this and exclude recovered frame from capacity conclusions. Require all seven sections in an accepted raw report; if recovery leaves any section missing, the attempt is incomplete and cannot pass.

## Attempt set, identity and evidence

No matching qualification receipt exists for physical SM-A600G/API 29/`armeabi-v7a`. Run: clean positive, clean rerun only after the first positive's cleanup is verified, then the verify-only negative control only after both positives pass and cleanup is verified. Every attempt uses a fresh Luna run, CHE-9610 window, claim and lease on the same reviewed revision, a new port/origin, evidence directory and Artemis session/run UUIDs, and exact package version reads. Require the 45-minute window and 40-minute lease, check the remaining bounded work (12 minutes of observation) and five-minute release reserve, and stop without extension if the remaining time is insufficient. Sol verifies release before the next grant. The first clean positive export is E5's proposed freeze input; the rerun is separate qualification evidence; exclude the control from freeze input.

For every attempt, after the terminal page state and before download, record a scoped Downloads listing of only `device-probe-android*.json` using serial-scoped ADB. After download, take the same listing and identify the one new exact path and filename. Pull only that exact path with `adb -s 52005dc458d6550f pull <exact-device-path> <attempt-host-directory>/`. Never use a wildcard pull, select an older file, or edit/reformat the bytes. Compare its SHA-256 with the visible `#sha`. Once that exact host copy is durable and its hash matches `#sha`, remove only the exact granted phone copy and verify that path is absent; do not hold the lease for issue attachment/readback. Preserve all three unedited exports for both CHE-12736 and CHE-12662.

Run host validation on the exact downloaded bytes. Require `provenance: measured`, identity matching the read-only receipt and captured UA, and complete valid telemetry in all seven named sections. Preserve all raw limit reasons. Keep the report's raw userAgent unchanged. App `DeviceInfo` at `4a0d61506c1a0b8f57eb2b95882df15c71239fda` has no serial field. Bind each raw hash separately to serial `52005dc458d6550f`, model, API/ABI, Luna run, lease, window, attempt/session/run IDs, package version reads, port, origin and artifact digest. E5 must reconcile this identity receipt with its serial requirement before freeze.

Preserve native command, marker, process exit, complete test summary, trace, wait schedule, screenshots, raw download, hash, host validator output, identity receipt, origin/port record and cleanup receipt per attempt. Native `ARTEMIS_ASSERTION_EXIT=<n>` and process exit must agree. Any `Error cleaning agent`, cleanup exception, traceback, missing marker, marker mismatch or exception after the marker invalidates the result. Positive marker/exit are both `0`; negative-control marker/exit are both `1`; incomplete native evidence is `2` and is never PASS.

## Pinned preflight and cleanup goals

The following goal text is fixed. Run it as a separate Artemis invocation inside the same granted Luna admission as that attempt's probe. It is not a separate device admission. Sol verifies release after cleanup. Any uncertainty keeps the phone unavailable.

**Preflight goal — before opening the probe page:**

```text
Open Chrome Settings → Site settings → All sites. Filter the visible list to localhost. Capture a screenshot and record the complete filtered result, including whether any localhost entry is present. If there is any entry, the filter is uncertain, or the full result cannot be read back, STOP before opening the probe. Do not clear, open, or change any site data. Return Chrome to its prior foreground state. Do not release the lease from this invocation; Luna restores run-owned setup and releases after this attempt's cleanup.
```

**Cleanup goal — after evidence has been copied and hash-checked, before release:**

```text
In Chrome Settings → Site settings → All sites, filter to localhost. Identify the exact localhost:<PORT> origin used by this attempt. Before selecting Clear & reset, record the displayed target text and capture a screenshot. Stop without clearing if the target is not exactly this attempt's origin, if Chrome groups origins and the filtered baseline was not empty, or if every affected item cannot be proven run-owned. A grouped localhost item is eligible only when the preflight baseline was empty and this attempt is the only origin that was opened since that baseline. Select only the verified target and choose Clear & reset. Capture the confirmation and final filtered readback. Require visible evidence that the exact target is absent or its storage is zero, plus a readback that IndexedDB and the rmxp-device-probe database are removed. If the UI does not expose enough evidence to verify IndexedDB removal, stop and mark cleanup NOT-VERIFIED; do not infer success. Never clear all Chrome data or any other origin.
```

The preflight confirms only that the localhost filter returned a complete result. An empty baseline does not prove that Chrome can expose or safely remove the later attempt origin. The first cleanup is the first removal evidence, after the attempt has written data. If preflight fails, Luna stops before opening the probe and restores/releases. Sol coordinates recovery if any cleanup is NOT-VERIFIED.

## Permission, cleanup and release

All listed cleanup permissions must be in the grant before device access. Luna owns cleanup on every exit; Sol verifies lease release. No broad Chrome clearing, personal-data access, shared ADB reset, or retained changes.

- **Screen timeout:** restore the exact pre-run `screen_off_timeout` after each attempt and verify the readback.
- **Helpers/accessibility:** restore the exact prior `enabled_accessibility_services` and `accessibility_enabled` values. Remove only helper packages shown absent before and installed by this run. Never replace/remove pre-existing packages. Reconcile the broker snapshot diff.
- **Chrome storage permission:** compare the scoped permission snapshot before and after. Revoke only the exact permission newly granted by this run using serial-scoped `adb -s 52005dc458d6550f shell pm revoke com.android.chrome <exact-permission>`. Restore and verify every prior permission state.
- **Download:** once the exact host copy is durable and its SHA-256 matches the visible `#sha`, remove only its exact device path with serial-scoped `adb -s 52005dc458d6550f shell rm -- <exact-device-path>` and verify that exact path is absent. Do not delete older or unrelated files. If permission to remove and verify the exact file is missing, stop before access.
- **Origin and IndexedDB:** follow the pinned cleanup goal above for only this attempt's `http://localhost:<PORT>` origin and its IndexedDB, including `rmxp-device-probe`. The grant must authorize this exact UI cleanup. The first cleanup is the first evidence that Chrome exposes and removes the exact attempt origin. Sol verifies release after Luna completes cleanup. If the exact port cannot be identified or removal cannot be verified, mark cleanup NOT-VERIFIED, stop further attempts and keep the phone unavailable for Sol-coordinated recovery.
- **Transport/server:** remove only this serial's exact reverse mapping with `adb -s 52005dc458d6550f reverse --remove tcp:<PORT>`, verify it is absent from `reverse --list`, stop only the recorded host server PID, and verify that PID is gone.
- **Browser/workers:** close only this run's probe tab and stop only this run's Artemis/helper processes. Restore all authorized settings and permissions. Reconcile every mutation and run-owned file in the receipt.

Before each attempt and cleanup, check lease time. On every exit—including admission stop, prompt refusal, positive failure, negative-control result, exit 2, timeout, tab/helper/runner/server crash, uncertain state or lease expiry—stop owned work, restore changes, collect evidence, clean exact downloads and origin data, then release promptly. A failed cleanup is `NOT-VERIFIED`; stop subsequent attempts, leave the phone unavailable and name the recovery owner. Never hold the phone for review.

After release is verified, attach identical unedited exports for all attempts, identity receipts, Artemis evidence, host validation and cleanup/release receipts to both CHE-12736 and CHE-12662, then read back both issues. The testcase remains provisional and the probe remains **NOT-RUN** until both independent reviewers approve the exact same revision and Sol issues a fresh CHE-9610 grant and active lease for each Luna run.
