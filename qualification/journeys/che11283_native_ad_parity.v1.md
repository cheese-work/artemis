# CHE-11283 native ad parity testcase

Revision 4 corrects six findings from the r3 scope review. This candidate remains provisional and NOT execution-ready because the required diagnostic emitters and preserved-build provenance remain unresolved. AC3 and CHE-11231 are NOT-RUN. No device command or Artemis testcase execution is authorized by this revision task.

## Frozen inputs and source pins

- App repository: `https://github.com/tevo-studio/sa004-vpn`.
- Base source: `81435a4cd07b250bb87145b87ea44f3cf41f91e0`; fix source: `8b58cd992a1f5a9c71092a503cb0b5cf02cdc6f0`.
- Both APKs: `adsTestDebug`, package `com.evo.vpn.proxy.free.fast.secure`; hashes in receipt. APK bytes are the preserved Slice 3 artifacts from `01a24ee1-604c-79cf-aa05-4976ab573127`. CHE-11283 AC3 explicitly permits this existing test mapping's Google sample native unit. Do not describe the mapping as absent; no new override is introduced. The unit ID alone cannot distinguish 1_1 from 1_2.
- Base APK SHA-256: `13d56b771c9c3d09972ab7bce9be972be152fb06d2dbffa23a633d2713e70afb`; fix APK SHA-256: `158e2416bfa8689392e3301ab9cb5be404ffb2de28be3db38a47b25614c11772`.
- Runner: `https://github.com/cheese-work/artemis`, commit `c84692c42b3fe87651a46bdffcaea157b826fc21`. Receipt pins `assertion_exit.py`, `commands/run.py`, `checker.json`, `checker.py`, `planner.json`, and `plan_grammar.py` by SHA-256.
- Target requirement: admitted Galaxy S9 SM-G965F, API 28, `arm64-v8a`; expected serial `2285349f38057ece` on `congvc-X99`. The current record says this serial is quarantined; Sol owns recovery. Do not execute until Sol verifies release and issues fresh admission.
- Required slot: `native_language_1_2_new`. The app has no stable semantic slot selector: 1_1 and 1_2 share the same large layout. Use the visible `Choose Language` heading and `English` row; the selection indicator is screenshot-only. No icon accessibility label is verified in the pinned source. The native callback alias identifies 1_2.

## Review and admission gate

Require two fresh, independent, non-author PASS verdicts on the exact receipt, journey, and goal hashes. Then Sol must record a fresh issue/serial/live-run/CHE-9610-window/exclusive-claim/owned-lease admission and verified prior release. Reviews do not grant device access. Keep no lease while reviews are pending. First-run qualification and CHE-387's acceptance baseline remain separate gates.

## Repeatable setup and state parity

For each attempt, use the pinned `--app-path` invocation as the sole install/replacement route. Record package before-state first. Because Artemis installs inside the run, verify package version/path/enabled/signing identity and pull/hash installed APK bytes against the preserved receipt after the run; label this identity check post-hoc. A mismatch blocks acceptance. Do not use a separate manual install or local-hash-only route. Start scoped capture before ordinary launch as described below.

Use identical state for every base and fix attempt: legitimate consent granted, unsubscribed, app enabled, same recorded network, VPN disconnected, and the same selected language. Record the exact observed values before each run. Do not change consent, ad IDs, request parameters, subscription, or network between builds. Do not click ads, add a test override, force callbacks, use mocks, or substitute builds.

From ordinary launch, complete legitimate consent if prompted. Use visible `Choose Language` heading and `English` row text as UI anchors. Capture raw epoch logcat without clearing shared buffers. Record host monotonic time around the tap and screenshot, a paired host/device clock sample, package UID, PID at capture start, and every PID transition. Require the exact `native_language_1_2_new` callback from the matching package UID/process during the attempt before taking the post-selection screenshot; the app prefetches 1_2 before selection, so the callback may precede the tap. Tap `English` once, do not tap Save, and keep Language open. The selection indicator is screenshot-only; preserve a post-tap screenshot showing the selected row and visible slot before leaving Language. A generic slot or 1_1 callback never qualifies.

## Positive goals and invocations

The exact goal texts are `qualification/goals/che11283_native_ad_parity.positive.txt` for both base and fix runs, and `qualification/goals/che11283_native_ad_parity.control.txt` for the control. The receipt carries each SHA-256. Do not paraphrase. Each invocation uses a fresh UUID session and run ID, separate trace and artifact directories, `--app-path` for the selected APK, `--locked-app com.evo.vpn.proxy.free.fast.secure`, `--device-serial` equal to the live admitted serial, `--profile pro`, `--verification-level final`, `--standalone`, `--assertion-exit`, `--test-name`, and `--traces-path`.

Example invocation (substitute the literal pinned goal file and per-attempt values; do not use a daemon worker):

```bash
export ARTEMIS_TRACES_DIR="$EVIDENCE_DIR/traces"
timeout --signal=TERM --kill-after=30s 1200s uv run artemis run "$(cat qualification/goals/che11283_native_ad_parity.positive.txt)" \
  --profile pro --verification-level final --standalone --assertion-exit \
  --device-serial "$ADMITTED_SERIAL" --locked-app com.evo.vpn.proxy.free.fast.secure \
  --app-path "$VERIFIED_APK" --session-id "$SESSION_ID" --run-id "$RUN_ID" \
  --test-name "CHE-11283-$BUILD-$ATTEMPT" --traces-path "$EVIDENCE_DIR/traces" \
  >"$EVIDENCE_DIR/artemis.stdout" 2>"$EVIDENCE_DIR/artemis.stderr"
```

The command has a 20-minute active bound followed by a 10-minute cleanup and release margin. The pinned CLI has no logcat probe. Use executor-owned raw logcat capture on the admitted serial without clearing shared buffers. Track PID transitions and correlate by package UID and paired host/device clock sample. Set only `ARTEMIS_TRACES_DIR`. After each run, record the resolved trace directory and verify the actual `data_engine.db` location beneath it using pinned runner path behavior; retain the database with the trace artifact. Do not set `DATA_ENGINE_DB_PATH`.

The planner parses each goal and generates assertions from its expectations; this generation is not a deterministic one-to-one transformation. Before interpreting any exit, compare the planner-produced assertion set and final `check_ledger.jsonl` against every intended goal assertion: exact item identities and count, unique identity, and one terminal status per assertion. Missing, merged, duplicate, or status-less entries invalidate even exit 0. The deliberate false control assertion must remain present and failed while every other control assertion remains present and passed. Checker has no logcat probe; an independent report check validates raw callback evidence and screenshot. Model summaries are not evidence. Missing evidence is NOT-RUN.

## Diagnostic observability blocker

The inspected app source has no verified emitter for required diagnostics. Cached bytecode findings do not have exact artifact/source provenance. `UIApplication.kt` logs the alias on success and `error.toString()` on failure. `AppsFlyerRevenue.kt` reads `response.adSourceName` for revenue attribution but does not emit ResponseInfo or adapter details. Cached mMonetize ads-core 0.0.27-rc45 and Google ads-mobile-sdk 1.3.0 AAR inspection exposed model class names but did not establish a runtime emitter. Resolved ad unit ID, actual request type, and first-base error code/domain/message/ResponseInfo/adapter evidence are NOT-RUN and block execution/acceptance. Do not infer them from source mappings or model summaries.

Smallest proposal for separate scope review: add debug-only structured instrumentation at actual request construction and native callbacks for resolved unit ID, request type, LoadAdError fields, ResponseInfo and adapter responses. This candidate makes no app/SDK edit, rebuild or APK change.

For the fix, capture the same fields, including its resolved ad unit ID and actual request type. The positive goal requires the real `native_language_1_2_new` `onAdLoaded` callback and visible slot in both clean fix attempts, correlated by PID, epoch timestamp, and run. Preserve the callback lines exactly as logged.

## Deterministic negative control

Run the control only after fresh isolated fix APK setup and the single install/signature/hash route above. Pin identical consent, subscription, enabled state, network, disconnected VPN, chosen language and model/provider. The false assertion is exactly `The Language screen title is exactly "This title is intentionally absent".` Validate the complete planner-produced ledger identity/count/status first. Require all other deterministic assertions present and passed, that false assertion present and the only failure, marker `ARTEMIS_ASSERTION_EXIT=1`, process exit exactly 1, and stderr free of infrastructure errors. Exit 2, missing marker or incomplete/merged/dropped ledger entries invalidates the control.

## Outcomes, time, and qualification

Each attempt has one consistent 1200-second active bound and 600-second cleanup/release margin. Schedule five serial attempt windows, one for each base/fix positive attempt and fix control; never stretch one lease across attempts. No base fill on all allowed paths means BLOCKED with full logs retained, AC3 NOT-RUN and device class unqualified. Base fill with complete evidence but fix failure means FAIL. Qualification requires a representative clean pass and rerun, expected control failure, artifacts and verified cleanup/release. A 30-minute window accommodates one attempt plus cleanup only; it cannot cover the five-attempt set.

## Evidence and cleanup

For every attempt, preserve exact invocation and goal digest; runner and source pins; model/provider effective for the run; sanitized environment/config record; app source/build/variant; local and installed APK hashes; issue, serial, live run, window, claim, and lease; before/after consent, subscription, enabled, network, VPN, language, package, IME, and settings snapshots; run timestamps; stdout, stderr, native assertion ledger/summary, exit marker/status, trace, screenshot, and raw scoped log. Record first-run and any explicitly authorized rerun separately. No retry is implicit.

After evidence capture, stop only the attempt's Artemis and logcat processes, force-stop only the target package, verify its final process/package state, restore settings changed by the attempt, and record before/after diffs. Return cleanup and normal release receipts to Sol. Sol independently verifies release before reuse. Quarantine or TTL expiry is not release; uncertain cleanup leaves the target unavailable with the named recovery owner.

The author did not access a device, run ADB, install or launch an APK, or execute Artemis. AC3 remains NOT-RUN. This candidate is not execution-ready because diagnostic emitters remain unverified. It requires two fresh independent non-author reviews after this material revision, separate resolution of the observability blocker, and fresh device admission. Sol verifies execution evidence and does not author or sign this candidate. PR #490 stays draft. No merge or rc on #488 before required proof and signed cross-lab PASS on the final head.
