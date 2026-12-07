# CHE-11263 E1a probe v4 — ads slot lifetime

This is an immutable, provisional authoring candidate. E1a remains BLOCKED / NOT-RUN until two fresh independent non-author reviews PASS this exact revision, permitted emitters and fixtures are established, and Sol records complete live admission and qualification bindings. No device, ADB, APK build/install, claim, lease or testcase execution is authorized by authoring.

## Frozen inputs and limits

- Plan: CHE-11255 r2 SHA-256 `d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855`, comment `01a24a77-b641-78d2-9baa-c4fc8ffea0d6`.
- App: `tevo-studio/sa004-vpn`, `release/1.1.2`, `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Runner: `cheese-work/artemis`, `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Read-only dependency: mMonetize rc45 `40e6b6720702e6949e5b07db414a08dfea5d4b00`.
- No root, hidden API bypass, new production telemetry, production edits before H1–H3, mMonetize edits, or Google demo native unit in committed or release code. One X99 slice is at most 40 minutes including preflight, setup, measurement, evidence, restoration, cleanup and release verification.

## Exact invocation and identity contract

After all execution gates are met, create one new evidence root `CHE-11263/<run_id>/`. Before any build or install, independently calculate the receipt SHA-256 (candidate identity), testcase SHA-256, adapter SHA-256, app source SHA-256 and verified APK SHA-256. Record those values in the run sheet. Session ID and run ID are fresh UUIDs. Pass these independent expected values to the adapter; do not copy expected identity from the observation manifest. Every observation artifact carries the same four identity fields.

Start the 40-minute monotonic deadline before preflight. A single foreground supervisor owns all steps. Stop starting new work at minute 37; stop measurement by minute 38; use minutes 38–40 only to restore state, stop owned capture/processes, save evidence and request Sol's release verification. A monotonic deadline check precedes every phase. A hard watchdog kills the supervisor at minute 40. If cleanup cannot finish by then, report incomplete cleanup and keep the device unavailable under the named recovery owner. Qualification is a separate admitted window, not extra time in the measurement slice.

Pinned Artemis invocation (the supervisor starts this under the remaining-deadline timeout):

```sh
env ARTEMIS_TRACES_DIR="$EVIDENCE/traces" DATA_ENGINE_DB_PATH="$EVIDENCE/data_engine.db" uv run artemis run --standalone --profile pro --assertion-exit --device-serial "$CLAIMED_SERIAL" --locked-app "$PACKAGE" --app-path "$VERIFIED_APK" --session-id "$SESSION_UUID" --run-id "$RUN_UUID" --traces-path "$EVIDENCE/traces" --test-name che11263-e1a-v4 "$EXACT_GOAL_TEXT"
```

The supervisor sets a deadline at start and wraps the whole orchestration process in `timeout --signal=KILL 40m`; each child receives only the remaining time. This includes setup and cleanup. There is no background continuation. Resolve the trace directory with the pinned runner's `artemis.runtime.trace_store.get_existing_trace_dir(session_id)` contract because finalization renames it to `{trace_id}_{PASS|FAIL|TESTFAIL}_{timestamp}`. Copy `check_ledger.jsonl` and `run_outcome.json` from that resolved directory into the evidence root after confirming both exist. Preserve the resolved source path in the run sheet. No literal bare-session path is assumed.

Invoke the adapter with explicit independent identity:

```sh
uv run python qualification/tools/e1a_ledger_exit_v4.py --ledger "$EVIDENCE/check_ledger.jsonl" --run-outcome "$EVIDENCE/run_outcome.json" --observation-manifest "$EVIDENCE/e1a_observation_manifest.json" --evidence-root "$EVIDENCE" --expected-session-id "$SESSION_UUID" --expected-run-id "$RUN_UUID" --expected-candidate-sha256 "$RECEIPT_SHA256" --expected-apk-sha256 "$APK_SHA256" --expect measurement
```

The adapter confines each referenced file under the evidence root, requires it to exist, verifies its digest and checks artifact identity against the independently supplied values. Manifest identity alone is not accepted. Native `run_outcome.json` is bound by its exact digest, resolved trace source, run command and session; runner versions that emit identity fields must match as well. The adapter reconciles all native records grouped by exact `(kind,item_text)`, across all attempts: any failed assert remains failed; verify takes its latest substantive status. It rejects unknown or planner-only rows, requires the seven exact assert IDs, checks native counters and retired entries, and rejects any unexplained planner count. Malformed direct inputs return JSON `inconclusive` / exit 2, never an uncaught exception.

Native exit 0 and adapter exit 0 mean all observations are complete and all seven assertions passed. A complete, observed assertion failure returns `failed` / exit 1. BLOCKED, NOT-RUN, unchecked, inconclusive, malformed or inconsistent evidence returns `inconclusive` / exit 2. A supported or rejected hypothesis is a diagnostic conclusion, independent of assertion validity; either can accompany exit 0. Exit 2 is never an evidence waiver or hypothesis result.

## Exact Checker goal and assertion criteria

Use this exact goal only after the named emitters, fixture and comparator exist. It declares exactly seven `assert` check lines. Each line's `item_text` is the corresponding ID verbatim. Do not create verify rows, extra/planner assertions, renamed IDs or retired items. For every ID: report `passed` only when its stated observation is complete and criterion holds; report `failed` only when complete evidence contradicts that criterion; report `inconclusive` when a field or stimulus is missing. Every verdict cites a concrete artifact path and observed values. Do not turn a rejected H1/H2/H3 hypothesis into an assertion failure when its measurement is complete.

```text
Use exactly these seven Checker assertions and no others. Quote each ID below verbatim as the entire item_text. Attach concrete artifact paths and measured values to every verdict. Missing required evidence is inconclusive, never failed and never waived.

E1A_H1_LISTENER_DELTA — passed when the same loaded-ad, AndroidView and observer identities remain fixed and direct global-layout and scroll-listener counts are captured before and after exactly 10, 100 and 1,000 unrelated updates; failed only if complete counts or identities contradict that procedure; otherwise inconclusive. Derive H1 supported when listener count increases at a settled checkpoint and rejected when all counts remain flat. Bind and/create/attach/detach counts are not listener-count substitutes.
E1A_H2_HOST_LIFETIME — passed when host identity, attach/detach/release and parent ownership are recorded at Ready, Running, Complete and rerun, including both hosts during the existing 350 ms AnimatedContent transition; failed only for a complete contradictory trace; otherwise inconclusive. Derive H2 supported for recreated or overlapping ownership and rejected for stable ownership. Host timestamps must correlate to the monotonic host clock with uncertainty at most 50 ms.
E1A_H3_CALLBACK_BOUNDARY — passed when callback signature, filter result, downstream emission and visible state are recorded for bandwidth-only, transport and validation/loss inputs, and the raw callback is compared to the isolated pinned 1.1.0 input; failed only for a complete contradictory trace; otherwise inconclusive. Derive H3 supported when the callback boundary matches the specified ordering/filter behavior and rejected when complete observations contradict it. Missing comparator or emitter is inconclusive.
E1A_CTL_H1_UNRELATED_UPDATE — passed only when exactly 10, 100 and 1,000 unrelated updates are observed and route/ad/view/observer identities remain fixed; failed for a complete wrong stimulus or changed fixed identity; otherwise inconclusive.
E1A_CTL_H2_PARENT_TRANSITION — passed only when Ready, Running, Complete and rerun stages plus both transition hosts and parent ownership are captured; failed for a complete ownership violation; otherwise inconclusive.
E1A_CTL_H3_BANDWIDTH_ONLY — passed only when the recorded input signature proves bandwidth changed and no other field changed, then records filter, downstream emission and visible state; failed for a complete non-bandwidth-only stimulus or contradictory propagation; otherwise inconclusive.
E1A_CTL_H3_GENUINE_CHANGE — passed only when transport and validation/loss changes are independently proven and their filter, downstream and visible-state outcomes are recorded; failed for a complete contradictory result; otherwise inconclusive.

Observe one loaded native ad slot without changing production behavior. Keep route, alias, variant, parent, loaded ad, consent and premium state fixed. On ConnectedResult perform the unrelated-update sequence. On SpeedResult observe Ready → Running → Complete → rerun. At NetworkChangeFilter apply bandwidth-only, then genuine transport and validation/loss changes. Preserve signatures proving each stimulus occurred. Do not infer listener counts from bind counts and do not claim an ANR fix.
```

## Evidence and hypothesis computation

Manifest schema is `e1a-observation-v4`. It has `complete`, all four expected identity fields, SHA-256 for the ledger and outcome, and exactly seven observations and seven artifact entries plus ledger/outcome entries. Each artifact entry is `{path,sha256}`; the referenced JSON file is inside the evidence root, exists, has the stated SHA-256 and embeds the independently expected identities, `assertion_id` and exact observation object. The adapter compares that object with the manifest observation. Capture identity, source, destination, digest, device/install metadata and monotonic timestamp in every artifact.

H1 observation values are integer `before_listener_count` and `after_listener_count`; `after > before` supports H1 and equality rejects H1. A decrease is invalid/inconclusive. H2 records ordered `host_events` at Ready, Running, Complete and rerun. Each event contains host ID, parent owner, attach/detach/release and monotonic host time. Multiple host IDs, multiple parent owners or overlapping attached hosts support H2; one stable host and owner with no overlap rejects H2. H3 values `callback_before_render` and `render_after_callback` must be booleans; both true supports the boundary hypothesis, while complete false ordering rejects it. `hypothesis_results` is recomputed from these measurements and must exactly match; text labels alone cannot determine it.

Controls preserve their stimulus fields in the bound artifact. Bandwidth-only requires `changed_fields` exactly `['bandwidth']` and a nonempty input signature. Genuine-change requires independent nonempty transport and validation/loss signatures. Missing fields keep the respective observation inconclusive. H1, H2 and H3 measurement results remain distinct from control outcomes and native assertion status.

Evidence includes the resolved runner trace path, copied ledger and outcome, all seven observation JSON artifacts, source/candidate/app/APK hashes, install identity, privacy-safe capture, screenshots and hierarchy, callbacks, lifecycle and parent-owner trace, adapter JSON and exit, cleanup/restoration evidence, command/stdout/stderr/exits, model/API/ABI, SDK compatibility, alias and fixture identity. Host/device time correlation records paired monotonic timestamps and the calculated uncertainty. H2 is inconclusive above 50 ms.

## Routes, fixtures, setup and qualification

Required routes are `navigation/ConnectedDestination.kt` → `ConnectedResult` using `native_success_new.alias`, and `activity/SpeedPresentation.kt` → `SpeedResult` using `native_speed_new`. Stable visible selectors and hierarchy signatures are not established; do not guess labels or coordinates. A permitted deterministic SDK-compatible successful-ad fixture is not established. H1's direct observer listener-count emitter, H2's host lifecycle/parent-owner emitters, H3's callback/filter/downstream/visible-state emitters, and the isolated pinned 1.1.0 raw-callback comparator/probe build are also not established. Each is a BLOCKED/NOT-RUN prerequisite owned by x99-codex-luna-2 until device-free source preflight records exact source, field, emitter and ending event, or records that none exists. Missing evidence is never waived.

Before access, require the exact live Sol grant: registered unrestricted X99 phone, serial, fresh dedicated Luna run, CHE-9610 issue/window ID/operator/ICT start and expiry, exclusive DLP-1 claim, owned lease, H1–H3 purpose, CHE-11263 attachment destination and named cleanup/release owner. Verify model/API/ABI against APK min/target SDK and native ABI. Sol handles admission and verifies release. Do not reset shared ADB, take a quarantine lease, or release on TTL alone. Preserve the applicable first-run class qualification route and CHE-387 acceptance baseline as separate gates.

Capture source/candidate/APK identity before installation. Start privacy-safe capture, install only the verified APK, record package/version/base APK identity, then launch. Any mismatch stops the run. Reset only package data after preserving consent/premium and network settings through an already documented permitted mechanism; restore and verify them. If a permitted restore method is absent, do not clear data. Stop only owned processes/capture, preserve evidence, and ask Sol to verify release. Uncertain cleanup keeps the phone unavailable with a named recovery owner.

Class qualification occurs in separate admitted windows: one clean representative pass, one clean rerun, then deliberate assertion failure. For the deliberate failure, apply 11 unrelated updates where the control expects exactly 10, preserving the observed count and unchanged route/ad/view/observer identities. Pass `--expect negative-control --token E1A_CTL_H1_UNRELATED_UPDATE`; the bound observation artifact must contain that token, purpose `deliberate_assertion_failure`, expected count 10 and actual count 11. Only that control assertion fails and the other six pass, producing exit 1. Any other/multiple failure, injected input without the expected observed count, or missing token evidence is exit 2. Keep clean runs and the deliberate failure distinct from measurement results. Qualification is not performed in the 40-minute measurement slice.

## Exit state

E1a is BLOCKED / NOT-RUN. Stable selectors, deterministic permitted fixture, H1 listener-count emitter, H2 lifecycle/parent emitters, H3 callback/filter emitters, isolated pinned 1.1.0 comparator/probe build, two fresh independent non-author PASSes and complete Sol admission remain prerequisites. No execution grant exists. Keep plan r2, app, runner and mMonetize pins, role separation, required artifacts, cleanup and release verification. No production fix or ANR attribution follows from this diagnostic probe.
