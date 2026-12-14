# CHE-12736 Android Chrome Capacity Probe — revision 1

This is a provisional Artemis testcase candidate for CHE-12736 and CHE-12662. It is a procedure, not execution evidence. The current probe is NOT-RUN.

## Pinned inputs

- Artemis repository: `https://github.com/cheese-work/artemis`.
- Artemis commit: `f9e9d60c17316577196358277a813555ad74f3bf`.
- CLI usage reference: `README.md` at the pinned Artemis commit.
- Live-run fixture reference: `docs/live-run-fixtures.md` at the pinned Artemis commit.
- Probe artifact: issue attachment `01a2754d-3850-71b9-bacb-40e018a7c6fd`, `device-probe-dist.tgz`.
- Probe artifact SHA-256: `eed74cc9a8b054ec434d26d4f00610abc8e1bb570c85d22ea5ced47c3259eb52`.
- Target: physical X99 SM-A600G, API 29, ABI `armeabi-v7a`, serial `52005dc458d6550f`.
- Read-only receipt: Android 10, `ro.board.platform=universal7870`, `MemTotal=2879240 kB`, package `com.android.chrome`, version `143.0.7499.109`.
- Artemis assertion contract: `artemis/interfaces/cli/assertion_exit.py` at the pinned commit.

Do not change the artifact, Artemis commit, target serial, package, Chrome version, testcase, or expected assertions. The receipt's lease was released and verified. It is not an execution grant. Sol must issue a fresh run-bound grant with the permitted actions, exact serial, evidence destination, and cleanup owner before any Chrome or Artemis device action.

## Admission and artifact preflight

1. Read the issue-visible fresh grant and confirm it names CHE-12736, X99 `rig`, serial `52005dc458d6550f`, the executing Luna run, the active exclusive lease, allowed Chrome/Artemis actions, both evidence issues, and the cleanup owner. Verify the lease is active for the executing run. Stop if any field is missing, expired, contended, or refused.
2. Verify the downloaded artifact SHA-256 against the pinned digest. Extract it into a run-owned host directory. Compare every served file byte-for-byte with the extracted package before opening the phone URL. Record the HTTPS origin, host directory, per-file digest comparison, and time in the run receipt. Stop if the host cannot serve this exact package over HTTPS.
3. Give each of the three attempts a fresh isolated HTTPS origin with no prior storage for this probe. Use a distinct host or port per attempt. Do not reuse a Chrome origin or clear existing Chrome site data. If an isolated origin cannot be provided, stop as BLOCKED.
4. Create one evidence directory and fresh, distinct Artemis `session-id` and `run-id` UUIDs per attempt. Record the exact command, origin, serial, lease, run IDs, and timestamps. Keep the phone awake with Chrome in the foreground only for the admitted run.

The artifact auto-detects Chrome and Android OS from the browser user agent. Verify the fields show Android, Chrome, and `143.0.7499.109`; do not type over a mismatch. Enter model `SM-A600G`, chip `universal7870`, and nominal RAM `3` GB from the read-only receipt. Check the physical-device box. Keep the standalone-PWA box unchecked because this testcase runs in Chrome, not as an installed PWA. Stop if the page identity or detected version differs.

## First-run qualification decision

At authoring time, `qualification/` has no qualification receipt matching SM-A600G, API 29, and ABI `armeabi-v7a`. Treat this run set as the first qualification for this physical device class. Run the clean positive attempt, its clean rerun, and the negative control below. Do not claim the class qualified until all three outcomes and cleanup are verified.

`qualification/evidence_schema.v1.json` describes Gate 1 model/tier attempt reconciliation. Its target, tier, manifest digest, and reconciliation fields do not describe this browser-capacity probe. Do not fabricate those values or use that schema as the PWA report. Retain the native Artemis run evidence and the PWA's unedited JSON exports as specified below.

## Fixture and state isolation

Use the fresh HTTPS origin assigned to this attempt. Do not sign in, enter an account, or open any unrelated site. Use only this PWA page. Set the same device fields for all attempts. Each attempt starts at a new origin, which isolates its localStorage and IndexedDB without clearing any existing Chrome data.

The page's Reset button removes only `rmxp-probe-results` and `rmxp-probe-journal` from the current origin. It does not clear IndexedDB. Do not use Reset as proof that the full origin is clean. Do not clear Chrome data, browser history, downloads, cache, or shared ADB state.

If an attempt is interrupted, save its partial trace and report it as infrastructure-failed or incomplete. Do not resume a killed attempt and do not turn it into a pass. The explicit clean rerun is a separate attempt after a complete positive pass; it is not a retry to repair a failed attempt.

## Positive assertions

For the clean pass and clean rerun, use Artemis Pro with standalone mode, final verification, explicit serial, and a Chrome package lock. Ask Artemis to:

1. Open only the assigned HTTPS origin in `com.android.chrome`.
2. Confirm the page identifies itself as the RMXP device probe and that the automatic fields report Android, Chrome, and Chrome `143.0.7499.109`.
3. Enter the attested device fields above and confirm the physical-device control is checked.
4. Press **Run / resume** once and wait for the five probe phases (`gpu`, `pcm`, `fetchDecode`, `audioOverlap`, `frame`) to finish. Do not press again if the attempt errors, stalls, or the browser kills the tab.
5. Assert that the page reports a complete JSON result with `provenance` equal to `measured`, no `INVALID` verdict, all five capacity phases present, `heartbeat` and `idbWrite` present, and device fields matching the pinned model, chip, RAM, OS, browser, version, and physical state.
6. Assert that the rendered summary includes GPU, PCM, fetch/decode concurrency, audio overlap, and frame p95 metrics. Record screenshots of the completed page and the JSON output without navigating to another site.
7. Press **Download JSON** once. Copy the exact resulting `device-probe-android.json` from the run's download location into the host evidence directory. Do not edit, reformat, regenerate, or hand-transcribe it. Record its SHA-256 and verify the copied bytes match the downloaded file.

The native Artemis assertion exit contract is the pass/fail oracle: a completed run with all native assertions passing exits 0; a completed assertion failure exits 1; missing or incomplete evidence exits 2. A zero exit without the completed evidence and the assertions above is not PASS. Exit 1 is FAIL. Exit 2, timeout, missing trace, or missing export is BLOCKED/INCOMPLETE, never PASS.

## Three-attempt qualification set

1. **Clean pass:** execute all positive assertions on the first fresh origin. Preserve the complete report and unedited PWA JSON export.
2. **Clean rerun:** after the first attempt passes and its cleanup is verified, repeat the same positive assertions on another fresh origin with new session and run UUIDs. Preserve a separate report and unedited PWA JSON export. Do not compare noisy measurements for equality; validate completeness, identity, and the same assertion contract.
3. **Negative control:** after both positive attempts pass and their cleanup is verified, repeat the same probe and assertions on a third fresh origin. Add exactly one deliberately false final assertion: `The visible page contains MUST_FAIL_CHE12736_<run-id>.` The unique token must not appear on the page. All normal assertions must pass and only this assertion must fail. The completed native run must exit 1, and its failed item must name the false assertion and include observed evidence. Exit 0 means the control did not fail; exit 2 or incomplete native evidence means invalid control. Preserve the PWA JSON export as-is even though the separate Artemis negative-control assertion is expected to fail.

Keep positive and negative-control evidence in separate directories. Use a separate new origin and clean state for every attempt. Do not reuse or alter expectations between attempts.

## Checker scope and exit verification

The README documents `uv run artemis run` as the CLI entry point. `docs/live-run-fixtures.md` describes an Angular Workbench fixture on X99 with a loopback fixture server. That fixture does not use an Android device or a live Artemis backend, so it is not this testcase's runner or execution evidence.

The native contract in `artemis/interfaces/cli/assertion_exit.py` is the compatible pass/fail check for this browser testcase. It requires `--standalone`, `--profile pro`, an explicit `--device-serial`, and `--locked-app`; native evidence exits 0 for a complete pass, 1 for a completed assertion failure, and 2 for incomplete evidence.

At the pinned commit, `qualification/tools/checker_verdict_exit.py` validates Pocket Actual saved account/balance evidence. `qualification/tools/checker_negative_control_exit.py` validates CHE-3386 rendering assertion labels and its Checker ledger. Neither adapter accepts this PWA's native `test_summary` or its JSON report. Record their scope and digest in the receipt, but do not run them or add their unrelated assertions. If the native assertion summary does not contain complete evidence, classify the attempt as incomplete; do not infer a verdict from either unrelated adapter.

## Execution command shape

Run from the pinned Artemis repository root, only after the reviews and fresh grant. Use one command per attempt. Replace placeholders only with that attempt's UUIDs, isolated origin, and evidence path. Do not use `--app-path`; this target is Chrome viewing the pinned HTTPS PWA, not an APK install.

```bash
ARTEMIS_TRACES_DIR="<attempt-evidence-dir>" \
uv run artemis run "<positive-or-negative-control-goal with the assertions above and this attempt's unique token>" \
  --profile pro --verification-level final --standalone \
  --device-serial 52005dc458d6550f --locked-app com.android.chrome \
  --require-lease-handoff \
  --assertion-exit --session-id "<fresh-session-uuid>" --run-id "<fresh-run-uuid>" \
  --output-description "Return the observed page identity, all assertion outcomes, completed probe status, exact report values, and screenshot/export filenames. Do not report PASS without complete native evidence and the matching downloaded JSON."
```

The CLI contract also rejects chat sessions for `--assertion-exit`. Do not execute this command during authoring or before Sol's new grant.

## Evidence delivery and cleanup

For every attempt, preserve the command, exit code, native result and `test_summary`, Artemis trace, screenshots, isolated origin, exact session/run UUIDs, downloaded raw JSON and its SHA-256. Record the probe artifact hash and all file comparisons. Preserve a separate verdict for each positive attempt and for the negative control.

After the last attempt, preserve the evidence before cleanup. Close only the Chrome tab and processes owned by this run. Remove only the run-owned host serving directory and downloaded copies after durable evidence delivery. Do not clear pre-existing browser data or change device settings. Stop any run-owned server and verify no run-owned worker remains. Release the exact lease promptly. Sol verifies release. If cleanup or release is uncertain, report NOT-VERIFIED, leave the phone unavailable, and name the recovery owner.

Attach the identical unedited PWA JSON files, Artemis traces, screenshots, exit receipts, and cleanup receipt to both CHE-12736 and CHE-12662. Read back each attachment on both issues. Keep the probe NOT-RUN until the two independent testcase reviews accept this exact candidate and Sol issues a fresh execution grant.
