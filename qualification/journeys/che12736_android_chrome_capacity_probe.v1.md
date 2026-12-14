# CHE-12736 Android Chrome Capacity Probe — revision 2

This is a provisional Artemis testcase candidate for CHE-12736 and CHE-12662. It is not execution evidence. The probe is **NOT-RUN**. This revision addresses the findings from x99-claude-sonnet and x99-claude-opus on revision 1.

## Pinned inputs and boundaries

- Artemis repository: `https://github.com/cheese-work/artemis`.
- Artemis commit: `f9e9d60c17316577196358277a813555ad74f3bf`.
- Runner references at that commit: `README.md`, `docs/live-run-fixtures.md`, `artemis/interfaces/cli/commands/run.py`, and `artemis/interfaces/cli/assertion_exit.py`.
- Evidence reference: `qualification/evidence_schema.v1.json`. It describes Gate 1 reconciliation, not this PWA report.
- Referenced checker adapters: `qualification/tools/checker_verdict_exit.py` and `qualification/tools/checker_negative_control_exit.py`. Their scopes are unrelated; do not execute them for this probe.
- Probe artifact: attachment `01a2754d-3850-71b9-bacb-40e018a7c6fd`, `device-probe-dist.tgz`, SHA-256 `eed74cc9a8b054ec434d26d4f00610abc8e1bb570c85d22ea5ced47c3259eb52`.
- Probe source: `tools/device-probe` at `4a0d61506c1a0b8f57eb2b95882df15c71239fda`. The host validator must come from this digest-verified artifact/source.
- Target: physical X99 SM-A600G, API 29, ABI `armeabi-v7a`, serial `52005dc458d6550f`; Android 10; `ro.board.platform=universal7870`; `MemTotal=2879240 kB`.
- Read-only Chrome receipt: package `com.android.chrome`, versionName `143.0.7499.109`. The phone's user-agent value was not observed in that receipt.
- The Artemis assertion contract is `artemis/interfaces/cli/assertion_exit.py` at the pinned commit. Record its digest and the digests for `run.py`, both named checker adapters, and `evidence_schema.v1.json` in the candidate JSON.

The receipt's lease was released and verified. It is not an execution grant. Sol must issue a fresh run-bound CHE-9610 grant and active exclusive lease before any device access. The grant must enumerate the exact serial, all device mutations and reads below, origin transport, evidence destinations, cleanup owner and permitted cleanup. No retained device changes are authorized. Stop on missing or unclear authorization, lease contention, refusal, insufficient remaining lease time, unexpected pre-existing state, or uncertain cleanup.

## First-run qualification and attempt outcomes

No matching qualification receipt was found for SM-A600G/API 29/`armeabi-v7a`. The set below is first-run qualification for this device class: one clean positive, its clean rerun after verified cleanup, and one deliberate assertion failure. Qualification requires both positive runs to pass the full oracle, the negative control to fail exactly as specified, complete evidence, and verified cleanup/release. Do not call a renderer tab kill a failed attempt by itself: one documented same-origin resume per killed phase is permitted within that attempt. The journal's `tab-killed` limit is retained as the measured outcome. Any metric from the recovered `frame` phase is excluded from recovered capacity conclusions. A kill of the Artemis helper, uiautomator, runner, or host server is `INFRA-FAILED`; it is never a product FAIL or a passing recovery.

A positive attempt can PASS only when its pinned Artemis assertions pass, process/marker checks pass, host validation passes, all seven telemetry sections are complete, and cleanup is verified. A page-reported capacity limit can still be a valid measurement when `provenance` is `measured`; retain every limit reason. A missing section, incomplete report, host validation error, failed helper/runner, or uncertain cleanup is `BLOCKED/INCOMPLETE` or `INFRA-FAILED`, never PASS. A completed product assertion failure is FAIL. Do not rerun a failed positive as the qualification rerun.

## Admission and preflight

1. Read the issue-visible grant and verify it names CHE-12736, X99 `rig`, serial `52005dc458d6550f`, this live Luna run, active exclusive lease, CHE-9610 window, evidence destinations CHE-12736 and CHE-12662, and Sol as release verifier. Confirm remaining lease time before every attempt and every cleanup. It must cover the bounded attempt and cleanup. If not, stop, clean up and release; do not extend the run or start another attempt without a fresh grant.
2. Verify the archive digest above. Extract it to a run-owned host directory and compare each served file with the archive. Record file hashes, directory, origin and timestamps. Serve the exact files with a run-owned host server on X99. Use `adb reverse tcp:<never-before-used-port> tcp:<same-port>` and `http://localhost:<port>`; Android treats localhost as a secure context for `crypto.subtle`. Each attempt gets a distinct never-before-used port and a fresh origin. The grant must explicitly permit the reverse and server. Never install a CA, bypass a certificate warning, or inspect/clear existing Chrome site data.
3. Before Artemis setup, record a scoped package snapshot for the required helper packages and the exact values of secure settings `enabled_accessibility_services` and `accessibility_enabled`, plus system setting `screen_off_timeout`. Do not enumerate personal files or unrelated app data. If Artemis needs to install its accessibility helper or uiautomator2 fallback, enable the accessibility service, or change the screen timeout, each action and exact restoration must be listed in the grant. Do not overwrite an unexpected helper version or setting. Keep the helper's memory/process overhead present and disclose it in each report receipt; do not attribute it to the probe's device capacity.
4. If Chrome presents first-run welcome or terms, proceed only through the required non-account welcome/terms screen. Decline sign-in and sync. Deny or dismiss notification prompts. Do not add an account, enable sync, import data, accept unrelated permissions, or open another site. Stop if Chrome requires an account or an unapproved change.
5. Record Chrome's read-only package versionName with `dumpsys package com.android.chrome` immediately before and after every attempt. Both must equal `143.0.7499.109`. At the first admitted preflight, capture the page's automatically detected user-agent/browser/OS values without editing them. Record the exact displayed values and screenshot; accept the observed Chrome value only if it identifies major version 143. The expected UA is not pre-assumed: the phone UA remains unobserved until this step. Keep the field's detected value unchanged. If the page does not identify Android 10 and Chrome major 143, stop and record the discrepancy; do not type over an automatic field.
6. For each attempt create a separate evidence directory and fresh Artemis session/run UUIDs. Record lease remaining time, serial, run, origin/port, package version reads, helper/settings snapshot, and all command lines. Keep Chrome foreground. Temporarily set the screen timeout only if the grant permits it; record and restore the exact prior value. Do not use device-wide stay-awake or change any other setting.

Enter the exact visible form labels for the device fields: **Model** `SM-A600G`; **Chip** `universal7870`; **RAM (GB)** `3` (the form defaults to 4, so overwrite it); and the **Physical device** control checked. Preserve the automatically detected OS/browser/version fields. Keep the standalone-PWA control unchecked. Before running, require the page's `#verdict` text to equal `Incomplete. Done: none.` and `#log` to be empty. If the UI differs, do not press Reset on an origin with unknown state; stop and use a new unused origin.

## Isolated origin and recovery

Each attempt uses its own localhost port and origin. This isolates that origin's localStorage and IndexedDB without touching any prior Chrome data. At the end of each attempt, use only the page's **Reset** control to remove `rmxp-probe-results` and `rmxp-probe-journal` for that run-owned origin, then remove only that origin's storage through Chrome's per-origin site-data UI if the grant permits it. Record the before/after origin state. Do not clear global Chrome data, history, cache, downloads, or other origins. If origin data cannot be removed and verified, stop before the next attempt and report cleanup `NOT-VERIFIED`.

Start each phase once. If Chrome kills only the probe tab, reopen the same exact origin and press **Run / resume** once for that killed phase. Never press Run/resume twice for the same phase. Record the kill, `recovered: tab was killed during <phase>` log line, phase, screenshots and `tab-killed` journal limit. This is recovery inside the same attempt, not a rerun. If another kill occurs in that phase, recovery state is ambiguous, or the helper/runner dies, stop that attempt as `INFRA-FAILED` or `BLOCKED/INCOMPLETE`. Artemis must remain passive while the page runs: do not issue actions, screenshots, or polling steps until one terminal wait condition holds: `#verdict` is non-empty, `#out` starts with `Incomplete`, `#log` contains an `error:` line, or the hard timeout of 10 minutes expires. Record which condition ended the wait. Never treat `frame` data from a recovered phase as recovered capacity.

## Pinned Artemis assertion goals

Use these exact goals. Each numbered assertion must appear as a distinct item in the Artemis trace plan and have an observed result. Positive runs require exactly 7 passed assertions and 0 failed assertions. The native summary must be complete and its counts must match. Host checks below are mandatory and are not delegated to model judgment.

**Positive goal (used unchanged for both positive attempts):**

1. The page title and visible identity identify the RMXP device probe.
2. The automatically detected OS is Android 10 and the automatically detected browser is Chrome with major version 143; preserve the exact detected version string and do not edit it.
3. The visible device fields are Model `SM-A600G`, Chip `universal7870`, RAM (GB) `3`, and Physical device checked; standalone-PWA is unchecked.
4. Before Run/resume, `#verdict` is exactly `Incomplete. Done: none.` and `#log` is empty.
5. After the run, `#verdict` starts with `valid.` and visibly includes GPU, PCM, fetch/decode concurrency, audio overlap, and frame p95 summary labels. A recovered `frame` phase is excluded from capacity conclusions and is identified as recovered in the receipt.
6. `#sha` contains exactly 64 lowercase hexadecimal characters after terminal completion.
7. The trace records the terminal wait condition and screenshots of the visible identity, pre-run state, final `#verdict`, `#sha`, and recovery log when applicable; no assertion reads the large `#out` textarea.

Do not ask Artemis to assert that it can inspect the full JSON, `provenance`, `heartbeat`, `idbWrite`, or every device field in the report. These values are host-validated from the exact downloaded bytes.

## Exact host validation and evidence oracle

For every attempt, capture the Downloads listing filtered only to `device-probe-android*` immediately before and after **Download JSON**. Identify the one new file by exact path/name and timestamp. Pull only that file to the attempt evidence directory under the grant's explicit permission. Never copy a pre-existing file or use a wildcard pull. Keep the original phone filename in the receipt. Do not modify the downloaded bytes.

On the host, require all of the following before calling a positive attempt PASS:

- The file SHA-256 equals the page's `#sha` and is recorded alongside the untouched raw file.
- The JSON parses and `validateReport` from the digest-verified probe build returns zero errors.
- The report has `provenance: measured`, exact device identity values (model `SM-A600G`, chip `universal7870`, nominal RAM `3`, Android 10/API 29, Chrome detected value recorded at preflight, and physical true), and complete telemetry for all seven sections: `gpu`, `pcm`, `fetchDecode`, `audioOverlap`, `heartbeat`, `idbWrite`, and `frame`. Preserve the raw report's user-agent value without substituting the package version. Preserve every limit reason. `frame` telemetry remains present, but a recovered `frame` result is excluded from recovered capacity conclusions.
- The raw report hash is bound in a separate identity receipt to this issue, serial `52005dc458d6550f`, Luna run ID, lease ID, attempt/session/run IDs, Chrome package versionName reads, artifact SHA, and the exact raw JSON filename. The application `DeviceInfo` at app commit `4a0d61506c1a0b8f57eb2b95882df15c71239fda` has no serial field; do not claim otherwise or edit the report to add one. E5 must reconcile this separate serial binding with the existing serial requirement before freeze.
- Artemis process exit agrees with exactly one `ARTEMIS_ASSERTION_EXIT=<n>` marker: positive marker and exit code both 0; control marker and exit code both 1. Require the marker to be the final marker, and reject any `Error cleaning agent`, cleanup exception, traceback, or process exit mismatch, including an exception after the marker. An exit 1 with a positive goal is FAIL. Exit 2, timeout, absent marker, missing trace, failed host validation, missing export, or cleanup error is BLOCKED/INCOMPLETE or INFRA-FAILED, never PASS.

Preserve unedited PWA JSON, Artemis trace, screenshots, stdout/stderr, exact process exit, marker, host validation output and identity receipt. Keep the seven-sections check separate from the Artemis-visible UI assertions. The first clean positive export is E5's proposed freeze input for CHE-12662. The second positive is the independent rerun. Exclude the negative-control export from freeze input.

## Three-attempt qualification set

1. **Clean positive:** use the positive goal on a fresh origin. Include at most one same-origin resume per killed phase under the recovery rules. Complete every host check and cleanup before attempt 2.
2. **Clean rerun:** only after attempt 1 passes and cleanup is verified, repeat the unchanged positive goal with a new unused origin/port, new session/run UUIDs, and separate raw export and identity receipt. Do not compare noisy metric values for equality. Require the same completeness, identity and assertion contract. Complete cleanup before attempt 3.
3. **Verify-only negative control:** only after both positive attempts pass and cleanup is verified, repeat the same probe and positive assertions, then add exactly one deliberately false assertion: `The visible page contains MUST_FAIL_CHE12736_<run-id>.` The unique token must not appear in any form field or visible page. Do not type it or alter any expected result. Require exactly 7 passed and 1 failed assertion, with the single failed trace item naming this false assertion and containing observed evidence; the marker and process exit must both be 1. All ordinary host validation and complete telemetry checks still apply. Exit 0 means invalid control; exit 2, incomplete evidence, extra failure, missing token check, or cleanup exception also means invalid control. Preserve its unedited JSON but exclude it from freeze input.

For each attempt, stop before proceeding if the remaining lease cannot cover the attempt and cleanup, if any preflight value is unexpected, if any cleanup is uncertain, or if the origin, helper, setting, transport, or download is not reconciled. Record skipped attempts as `NOT-RUN`. Never wait for review while holding a phone.

## Runner invocation and native evidence

Run only from the pinned Artemis repository after both independent reviews approve the exact candidate and Sol issues a fresh execution grant and active lease bound to Luna's live run. Do not execute during authoring. The launcher must provide `ARTEMIS_DEVICE_LEASE_HANDOFF`; never print, copy into the report, or attach that secret. `--require-lease-handoff` requires the launcher-provided binding and is mandatory.

```bash
ARTEMIS_TRACES_DIR="<attempt-evidence-dir>" \
uv run artemis run "<exact positive goal above, or exact positive goal plus the single verify-only negative assertion>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff \
  --assertion-exit --session-id "<fresh-session-uuid>" --run-id "<fresh-run-uuid>" \
  --output-description "Return observed page identity, each numbered assertion result, terminal wait condition, completed report status, and screenshot/export filenames. Do not report PASS without complete native evidence, matching marker and process exit, and host validation of the exact downloaded JSON."
```

Do not use `--app-path`; this target is Chrome viewing the pinned PWA, not an APK install. `docs/live-run-fixtures.md` describes an Angular loopback fixture and is not this device testcase. The two checker adapters named above and `qualification/evidence_schema.v1.json` are documented references only; do not run them or fabricate their unrelated evidence fields.

## Mutations, cleanup, release, and delivery

Before the first attempt, the grant and receipt must list the exact proposed run-owned changes and restoration plan:

- **Helper packages and accessibility settings:** snapshot only the required helper package versions and the two named secure settings. Record install/enable actions if required. Restore the exact original settings. Uninstall only helper packages proven absent before the run and installed by this run. Do not overwrite or remove pre-existing packages. If exact restoration is impossible, stop and leave the device unavailable.
- **Screen timeout:** record the prior `screen_off_timeout`; change it only if explicitly granted; restore the exact prior value after each attempt.
- **Transport and host server:** record the unique `adb reverse` mapping and serving process. Remove that exact reverse and stop that exact process after each attempt; verify both are gone.
- **Downloads:** list only matching probe filenames before/after. Pull only the new attempt file. Delete only that exact run-owned phone file after both issues confirm durable attachment, and only when the grant permits it. Otherwise list it as residue with owner and leave release unverified.
- **Origin data:** use the current origin's Reset button, then remove only that unique run-owned origin's site data if explicitly granted. Verify its storage is gone. Never clear other Chrome data.
- **Artemis workers and browser:** close only the run-owned Chrome tab and stop only run-owned Artemis/helper processes. Restore settings/packages as above. Capture the broker snapshot diff and reconcile every mutation. No retained changes are authorized.

After each attempt, check remaining lease time, collect artifacts, perform and record cleanup, and release promptly if stopping. On every exit—including admission stop, missing binding, positive FAIL, control result, exit 2, timeout, renderer/helper/runner/host crash, uncertain state, and lease expiry—stop owned work, restore changes, release the exact lease and report the outcome. If cleanup is uncertain, mark `NOT-VERIFIED`, keep the phone unavailable, name the recovery owner, and do not start another attempt. Sol independently verifies release; Luna does not claim release verification.

Attach identical unedited JSON exports for all three attempts, identity receipts, Artemis traces, screenshots, exit/host-validation receipts, and cleanup/release receipt to CHE-12736 and CHE-12662. Keep the negative-control export out of freeze input. Read back each attachment on both issues. Include a finding-by-finding response to Sonnet 1–9 and Opus 1–10. The candidate remains provisional and the probe remains **NOT-RUN** until both reviewers approve this exact revision and Sol issues a fresh CHE-9610 grant and active lease. E5 must reconcile the separate serial receipt with the existing serial requirement before freeze.
