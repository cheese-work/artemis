# CHE-11283 native ad parity testcase

Revision 2 corrects the v1 selector, evidence, invocation, control, state, and outcome gaps. This is a device-free authoring candidate. AC3 is NOT-RUN. No device command or Artemis testcase execution is authorized by this revision task.

## Frozen inputs and source pins

- App repository: `https://github.com/tevo-studio/sa004-vpn`.
- Base source: `81435a4cd07b250bb87145b87ea44f3cf41f91e0`; fix source: `8b58cd992a1f5a9c71092a503cb0b5cf02cdc6f0`.
- Both APKs: `adsTestDebug`, package `com.evo.vpn.proxy.free.fast.secure`; hashes in receipt. APK bytes are the preserved Slice 3 artifacts from `01a24ee1-604c-79cf-aa05-4976ab573127`.
- Base APK SHA-256: `13d56b771c9c3d09972ab7bce9be972be152fb06d2dbffa23a633d2713e70afb`; fix APK SHA-256: `158e2416bfa8689392e3301ab9cb5be404ffb2de28be3db38a47b25614c11772`.
- Runner: `https://github.com/cheese-work/artemis`, commit `c84692c42b3fe87651a46bdffcaea157b826fc21`. Receipt pins `assertion_exit.py`, `commands/run.py`, `checker.json`, `checker.py`, `planner.json`, and `plan_grammar.py` by SHA-256.
- Target requirement: admitted Galaxy S9 SM-G965F, API 28, `arm64-v8a`; expected serial `2285349f38057ece` on `congvc-X99`. The current record says this serial is quarantined; Sol owns recovery. Do not execute until Sol verifies release and issues fresh admission.
- Required slot: `native_language_1_2_new`. The app has no stable semantic slot selector: 1_1 and 1_2 share the same large layout. The native scoped callback is the discriminator. Never treat a generic visible ad as proof of 1_2.

## Review and admission gate

Require two fresh, independent, non-author PASS verdicts on the exact receipt, journey, and goal hashes. Then Sol must record a fresh issue/serial/live-run/CHE-9610-window/exclusive-claim/owned-lease admission and verified prior release. Reviews do not grant device access. Keep no lease while reviews are pending. First-run qualification and CHE-387's acceptance baseline remain separate gates.

## Repeatable setup and state parity

For each base/fix positive attempt, install the matching preserved APK through Artemis `--app-path`; Artemis owns installation. Before installing, save issue-scoped package version/path, enabled state, consent state, subscription state, network type, VPN state, chosen language, default IME, and any settings Artemis may alter. Do not inspect other packages or personal data. Start from fresh app data by clearing only the target package, then verify the APK installed on-device by pulling only the target package APK and hashing its bytes against the corresponding receipt hash. If the pull/hash route is unavailable, report BLOCKED; a local hash is not installed-byte proof.

Use identical state for every base and fix attempt: legitimate consent granted, unsubscribed, app enabled, same recorded network, VPN disconnected, and the same selected language. Record the exact observed values before each run. Do not change consent, ad IDs, request parameters, subscription, or network between builds. Do not click ads or use test overrides, forced callbacks, mocks, or substitute builds.

From ordinary launch, complete legitimate consent if prompted and reach Language. Record visible stable anchors `Language` and the `English` row. Tap the `English` row once and do not tap Save. Confirm the selected-row indicator and the app's selected-language state. This selection causes `trackedSelection` and permits the 1_2 slot to render. Capture the screen before leaving Language. Because view hierarchy and screenshot cannot distinguish 1_1 from 1_2, accept the slot identity only from the exact `native_language_1_2_new` callback captured for the same PID and run. Preserve the ordinary visible-slot screenshot as separate evidence. Record callback epoch timestamp, PID, UID, run marker, and alias. Require the callback after the row tap and before navigation; a 1_1 callback never satisfies this case.

## Positive goals and invocations

The exact goal texts are `qualification/goals/che11283_native_ad_parity.positive.txt` for both base and fix runs, and `qualification/goals/che11283_native_ad_parity.control.txt` for the control. The receipt carries each SHA-256. Do not paraphrase. Each invocation uses a fresh UUID session and run ID, separate trace and artifact directories, `--app-path` for the selected APK, `--locked-app com.evo.vpn.proxy.free.fast.secure`, `--device-serial` equal to the live admitted serial, `--profile pro`, `--verification-level final`, `--standalone`, `--assertion-exit`, `--test-name`, and `--traces-path`.

Example invocation (substitute the literal pinned goal file and per-attempt values; do not use a daemon worker):

```bash
export ARTEMIS_TRACES_DIR="$EVIDENCE_DIR/traces"
export DATA_ENGINE_DB_PATH="$ARTEMIS_TRACES_DIR/data_engine.db"
timeout --signal=TERM --kill-after=30s 1800s uv run artemis run "$(cat qualification/goals/che11283_native_ad_parity.positive.txt)" \
  --profile pro --verification-level final --standalone --assertion-exit \
  --device-serial "$ADMITTED_SERIAL" --locked-app com.evo.vpn.proxy.free.fast.secure \
  --app-path "$VERIFIED_APK" --session-id "$SESSION_ID" --run-id "$RUN_ID" \
  --test-name "CHE-11283-$BUILD-$ATTEMPT" --traces-path "$EVIDENCE_DIR/traces" \
  >"$EVIDENCE_DIR/artemis.stdout" 2>"$EVIDENCE_DIR/artemis.stderr"
```

The command must return within the 30-minute active bound for that proof path. The pinned CLI has no logcat probe. Therefore run an executor-owned, PID-scoped host capture in parallel with Artemis, under the same admitted serial and run record: record `adb -s "$ADMITTED_SERIAL" shell pidof com.evo.vpn.proxy.free.fast.secure`; start `adb -s "$ADMITTED_SERIAL" logcat -v epoch --pid="$PID"` into a raw evidence file before launch; retain the unfiltered app-process log through the callback/diagnostic window; terminate only the capture process started for this attempt. Do not clear shared log buffers. Capture the app process UID from `dumpsys package` only if needed to disambiguate the PID. Keep raw logs private and attach a minimized excerpt with epoch, PID/UID, alias and run correlation.

The native Checker creates assertions from the literal `- assert:` lines in each goal. `artemis/utils/plan_grammar.py::parse_plan` parses those lines; `artemis/graph/graph.py` records native test summaries; `artemis/interfaces/cli/assertion_exit.py` maps complete results to exit 0/1/2. Checker has no logcat tool and cannot validate the callback log. The model must not summarize raw logcat as evidence or claim that native Checker verified it. For acceptance, require both (a) a complete native Artemis assertion result with `ARTEMIS_ASSERTION_EXIT=0`, and (b) an independent report check that the raw scoped log contains the real 1_2 callback with matching PID/run and timestamp after selection, plus visible-slot screenshot from that attempt. If either channel is absent, result is NOT-RUN/inconclusive. Never convert a narrative model summary into callback evidence.

For each base/fix attempt, preserve both the native real `onAdLoaded` line and the visible Language slot proof. On the first base attempt, also preserve the resolved ad unit ID and actual request type sent. Capture available `LoadAdError` code, domain, message, `ResponseInfo`, and adapter response lines from the same scoped process logs. If a field is not emitted or is not observable through the permitted capture, record it explicitly as NOT-RUN with the exact reason; that leaves the CHE-11231 diagnostic gate open and is not acceptance. Do not infer request type from source configuration or infer resolved unit ID from the build mapping.

For the fix, capture the same fields, including its resolved ad unit ID and actual request type. The positive goal requires the real `native_language_1_2_new` `onAdLoaded` callback and visible slot in both clean fix attempts, correlated by PID, epoch timestamp, and run. Preserve the callback lines exactly as logged.

## Deterministic negative control

Run the control only after a clean fix APK setup, clearing only the target package, reinstalling via `--app-path`, verifying installed APK bytes, and pinning the same environment. Use the control goal file. It contains deterministic Language UI assertions and one deliberately false title assertion; it has no live-network ad/callback assertions. The false assertion is exactly `The Language screen title is exactly "This title is intentionally absent".` Native Checker must pass the deterministic screen/row assertions and fail only that false assertion. Require marker `ARTEMIS_ASSERTION_EXIT=1`, process exit exactly `1`, and stderr free of runner, cleanup, device, or infrastructure errors. Exit `2`, any incomplete evidence, any unrelated failed assertion, missing marker, or nonzero infrastructure error invalidates the control; it is not an expected failure.

## Outcomes, time, and qualification

Run base first, then fix. Each allowed proof path has at most 30 minutes active investigation. If allowed proof paths yield no base fill, preserve full logs and CHE-11231 diagnostics, mark the proof BLOCKED, and leave AC3 NOT-RUN. If base loads with complete evidence but fix does not, mark FAIL and investigate the app fix. Do not call no-fill a code failure. Class qualification requires a representative clean pass and clean rerun plus the deliberate assertion failure, artifacts, and verified cleanup/release. If base never fills, qualification cannot pass; report the limitation and keep the device class unqualified. Reserve at least 10 minutes of the CHE-9610 window for verified cleanup/release; five 30-minute paths cannot fit one 30-minute lease, so each proof path needs a separately admitted window/lease or a leader-approved schedule that preserves the active bound and cleanup margin. Do not start if the allocated window cannot cover the planned path and cleanup.

## Evidence and cleanup

For every attempt, preserve exact invocation and goal digest; runner and source pins; model/provider effective for the run; sanitized environment/config record; app source/build/variant; local and installed APK hashes; issue, serial, live run, window, claim, and lease; before/after consent, subscription, enabled, network, VPN, language, package, IME, and settings snapshots; run timestamps; stdout, stderr, native assertion ledger/summary, exit marker/status, trace, screenshot, and raw scoped log. Record first-run and any explicitly authorized rerun separately. No retry is implicit.

After evidence capture, stop only the attempt's Artemis and logcat processes, force-stop only the target package, verify its final process/package state, restore settings changed by the attempt, and record before/after diffs. Return cleanup and normal release receipts to Sol. Sol independently verifies release before reuse. Quarantine or TTL expiry is not release; uncertain cleanup leaves the target unavailable with the named recovery owner.

The author did not access a device, run ADB, install or launch an APK, or execute Artemis. AC3 remains NOT-RUN. This candidate requires two fresh non-author reviews before any future execution; Sol verifies evidence and does not author or approve this candidate. PR #490 stays draft. No merge or rc on #488 before required proof and signed cross-lab PASS on the final head.
