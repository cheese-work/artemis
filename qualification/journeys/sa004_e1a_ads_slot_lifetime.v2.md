# CHE-11263 E1a probe v2 — ads slot lifetime

This immutable authoring revision defines one X99 slice capped at 40 minutes from executor start. It is device-free until two independent non-author reviews PASS these exact candidate hashes and Sol records the complete live admission and applicable class qualification on CHE-11263. No device, ADB, install, build, claim, lease, or testcase execution is authorized by authoring this revision.

## Frozen inputs and boundaries

- CHE-11255 plan r2 SHA-256: `d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855`.
- App: `tevo-studio/sa004-vpn`, `release/1.1.2`, commit `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Read-only mMonetize rc45: `40e6b6720702e6949e5b07db414a08dfea5d4b00`.
- Runner: `cheese-work/artemis` commit `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Before any later admitted execution, capture app source SHA and APK SHA-256 before install; then start privacy-safe capture; then install the verified APK and capture package/version/base APK identity; then launch. A missing or mismatched hash stops the run.
- No root, hidden-API bypass, new production telemetry, or production edit before H1–H3 measurements. No changes to mMonetize. The Google demo native unit remains local-debug-only and must never enter committed code or a release artifact.

## Candidate runner and ledger contract

For each admitted execution, the executor creates a fresh evidence root and session/run UUIDs. Invoke the pinned runner from the Artemis checkout:

```sh
ARTEMIS_TRACES_DIR="$EVIDENCE/traces" DATA_ENGINE_DB_PATH="$EVIDENCE/data_engine.db" \
uv run artemis run --standalone --profile pro --assertion-exit \
  --device-serial "$CLAIMED_SERIAL" --locked-app "$PACKAGE" --app-path "$VERIFIED_APK" \
  --session-id "$SESSION_UUID" --run-id "$RUN_UUID" \
  --traces-path "$EVIDENCE/traces" --test-name che11263-e1a-v2 \
  "$EXACT_GOAL_TEXT"
```

`--device-serial`, package, APK and run IDs must come from the live grant and verified artifact; this specification does not supply them. After each attempt, run:

```sh
uv run python qualification/tools/e1a_ledger_exit.py \
  --ledger "$EVIDENCE/traces/$SESSION_UUID/check_ledger.jsonl" \
  --run-outcome "$EVIDENCE/traces/$SESSION_UUID/run_outcome.json" \
  --observation-manifest "$EVIDENCE/e1a_observation_manifest.json"
```

The adapter reads only the latest `final#N` native Checker attempt, requires its sibling `run_outcome.json`, and separately requires `e1a_observation_manifest.json` with `complete: true`. Exactly these seven IDs must occur once each as `kind=assert`, with a native terminal status: three positives (`E1A_H1_LISTENER_DELTA`, `E1A_H2_HOST_LIFETIME`, `E1A_H3_CALLBACK_BOUNDARY`) and four controls (`E1A_CTL_H1_UNRELATED_UPDATE`, `E1A_CTL_H2_PARENT_TRANSITION`, `E1A_CTL_H3_BANDWIDTH_ONLY`, `E1A_CTL_H3_GENUINE_CHANGE`). Missing, duplicate, unknown, unchecked, or retired IDs are invalid evidence. The adapter uses the actual runner statuses `passed`, `failed`, `inconclusive`, and `unchecked`; it does not require a synthetic `checked` field. The adapter emits native `passed` / exit 0 only when all seven pass; a complete rejected hypothesis or failed control emits `failed` / exit 1; native `inconclusive` or `unchecked` (diagnosed in the observation manifest as `BLOCKED` or `NOT-RUN`), incomplete evidence, nonempty `run_outcome.tests.retired_items`, or malformed ledger emits `inconclusive` / exit 2. A negative result can reject a hypothesis; it does not invalidate complete observations. Observation completeness is enforced separately from hypothesis results: `e1a_observation_manifest.json` must set `complete=true` only if every required input, timestamp and output below is present; otherwise the adapter returns `inconclusive` / exit 2. `hypothesis_result` is `supported`, `rejected`, or `inconclusive`; missing evidence cannot produce `rejected`.

## Goal and surfaces

Use this exact goal text when the relevant emitters and fixtures have been approved and documented:

```text
Observe one loaded native ad slot without changing production behavior. On ConnectedResult, hold route, ad alias, variant, parent and loaded ad fixed while applying exactly 10, then 100, then 1,000 unrelated duration/rate/state updates. Record the same ad, AndroidView and observer identities; bind, create, attach, detach and release counts; directly observed global-layout and scroll-listener counts; and simultaneous parent ownership at each settled checkpoint. Then observe SpeedResult through Ready, Running, Complete, and one rerun using the existing native_speed_new slot and existing 350 ms AnimatedContent. Record old/new host identity and parent ownership throughout the transition. Finally feed identical bandwidth-only and genuine transport/validation capability changes through the existing NetworkChangeFilter boundary, record each input signature, filter result, downstream emission and visible-state result, and compare the isolated raw-callback behavior with 1.1.0 without changing the pinned release source. Preserve the app's consent and premium gates. Do not infer listener counts from bind counts or claim an ANR fix.
```

Concrete source routes are `navigation/ConnectedDestination.kt` → `ConnectedResult` using `VpnAppRemoteConfig.Ads.native_success_new.alias`, and `activity/SpeedPresentation.kt` → `SpeedResult` using `native_speed_new` with instance token `native_speed_new`. The route uses production app navigation; no resource-id or Compose test-tag selector for the ad host was found in the pinned source. A source-backed route-entry selector list and hierarchy signature are therefore a blocker: the journey must not guess visible labels or coordinates. Owner: x99-codex-luna-2. Ending event: pinned APK inspection records unique visible selectors for the ConnectedResult and SpeedResult routes, or records that no permitted stable route selector exists. Do not tap ads. The H3 source surface is `data/NetworkChangeFilter.kt` and `NetworkChangeFilterTest`; its events are not directly reachable through UI text selectors.

The ad fixture is one deterministic successful native-ad response bound to `native_success_new` for H1 and `native_speed_new` for H2. It must be an already-approved local-debug fixture that exercises the real SDK-compatible host and makes no ad request. No such fixture/emitter is established in this revision. Do not substitute an empty/fake ViewGroup, a synthetic bind count, or the Google demo unit as release code. This is a blocker owned by x99-codex-luna-2 until a permitted fixture is documented or source preflight records none exists.

## Observation and hypothesis contract

- **H1 — listener delta:** baseline after `onAdLoaded` and initial media binding settle; then 10/100/1,000 unrelated updates with route, alias, variant, parent and ad identity fixed. Record bind deltas and the same observer's global-layout and scroll-listener deltas. Repeatable listener growth correlated with updates supports H1. Complete flat listener deltas reject H1. Bind growth alone is insufficient. **BLOCKED / NOT-RUN** until an ordinary local-debug emitter can read listener counts without root or hidden APIs. Owner: x99-codex-luna-2. Ending event: a permitted emitter plus fixture is documented, or source preflight records none exists.
- **H2 — host lifetime:** on SpeedResult observe Ready → Running → Complete → rerun, plus 10/100/1,000 unrelated state updates only while each stage is stable. Record stable host token, view identity, create/attach/detach/release, parent identity and monotonic timestamps. During the existing 350 ms transition, capture both outgoing/incoming hosts and parent ownership; do not reparent one view or alter transition behavior. Unnecessary recreation or overlapping parent ownership supports H2; complete stable ownership rejects it. **BLOCKED / NOT-RUN** unless every required lifecycle and parent field has a permitted emitter. Owner: x99-codex-luna-2. Ending event: source preflight documents the emitters, or records the missing fields.
- **H3 — callback boundary:** provide a bandwidth-only input where only bandwidth changes while transport and validation remain identical; retain the input signature proving this stimulus occurred. Then provide one genuine transport change and one validation/loss change. Record callback signature, filter result, downstream emission, visible state and same-clock timestamps. Compare raw 1.1.0 callback behavior in an isolated diagnostic control; do not revert #486 or edit production. Identical bandwidth-only callbacks should emit nothing downstream after the first matching callback; genuine changes should propagate. H3 is complete only when the input proof and every output are captured. **BLOCKED / NOT-RUN** until source preflight identifies permitted callback emitters and an isolated 1.1.0 comparator. Owner: x99-codex-luna-2. Ending event: permitted emitter/comparator documented, or missing fields recorded.

Controls: `E1A_CTL_H1_UNRELATED_UPDATE` verifies the fixed ad/route/parent identity and exact stimulus count; `E1A_CTL_H2_PARENT_TRANSITION` confirms stage changes are marked intentional rather than update churn; `E1A_CTL_H3_BANDWIDTH_ONLY` requires the recorded input signature to differ only in bandwidth and a captured filter/downstream result; `E1A_CTL_H3_GENUINE_CHANGE` requires transport and validation changes to reach their expected downstream event. A control without its positive stimulus proof is inconclusive, not passed.

## Evidence, isolation, qualification and timing

Keep one directory per run under the granted CHE-11263 attachment destination: `manifest.json`, `e1a_observation_manifest.json`, `check_ledger.jsonl`, `source-and-apk-sha256.txt`, `package-install.json`, `capture/`, `screenshots/`, `hierarchy/`, `callbacks/`, `lifecycle/`, `adapter-result.json`, and `cleanup.json`. Include source/candidate/runner/APK pins, package/version, device model/API/ABI, Play services/module version, alias, route, fixture identity, all input/output values and units, exact command, stdout/stderr, exit, observer/ad/view identities when observable, callback input signatures, parent ownership, and references for every ledger row. Capture before install. Use monotonic timestamps for events and screenshots; record host UTC and device elapsed-realtime anchors at start/end, then calculate offset and drift. If the correlation uncertainty exceeds 50 ms for a 350 ms transition, H2 is inconclusive.

Require the admitted registered unrestricted X99 rig phone and Sol's fresh issue/serial/run admission, CHE-9610 operator window, exclusive DLP-1 claim, owned lease, and named cleanup/release owner. Check exact model/API/ABI and APK min/target SDK and native ABI compatibility before install. The currently reported free A7 is API 26, but it is not reserved or granted. Do not use an AVD unless no phone can be admitted and the reason is recorded on CHE-11263.

For first mutating qualification of this exact model/API/ABI class, use the same reviewed candidate in three separate fresh, issue-scoped executor runs: one clean representative pass, one clean rerun after package data reset, and one deliberate false assertion. Each run needs its own fresh CHE-9610 window, exclusive DLP-1 claim, owned lease and cleanup/release record. The pass and rerun require complete evidence and exit 0; malformed or incomplete evidence is exit 2 and never qualifies. The deliberate false assertion must fail only its uniquely named assertion and produce native `failed` / exit 1; an unrelated failure or exit 2 invalidates qualification. These qualification runs are distinct from the single E1a measurement slice capped at 40 minutes. Qualification is NOT-RUN until admission and reviews pass. Any applicable CHE-387 flake baseline remains separate.

One admitted measurement slice has a hard 40-minute wall-clock cap. Budget: 0–5 min device/APK and clock preflight; 5–8 min capture/install/launch; 8–16 min H1 stimuli; 16–24 min H2 stages and transition; 24–31 min H3 plus 1.1.0 comparison; 31–35 min ledger/adapter; 35–40 min stop capture, restore settings, cleanup, release verification and evidence manifest. If first-run class qualification cannot fit inside the same admitted window or any field is unavailable, stop without extending the slice; retain the blocker and schedule a separately admitted run. Before any later run, reset only this package's app data and its task-created evidence. Preserve consent/premium state by recording and restoring its exact prior value; do not clear shared data. Restore any network setting touched for H3 and verify the original state. Stop owned processes/captures, remove only exact task-created temporary files, record cleanup; Sol verifies release. Uncertain cleanup keeps the phone unavailable with a named recovery owner.

## Current blockers and terminal behavior

Current state: BLOCKED / NOT-RUN. No stable route-entry selector, deterministic approved ad fixture, emitter for H1 counts, H2 lifecycle/parent fields, H3 callback/filter outputs, or isolated 1.1.0 raw-callback comparison has been established. Owners and ending events are listed above. Also required: two fresh independent non-author PASSes on this exact revision and Sol's complete fresh phone admission/bindings. Plan r2 PASS, broker inventory, a visible phone, or a receipt is not a grant. Do not start execution until every gate is current. At 40 minutes or an earlier blocker, stop and report exact missing fields, owner and ending event. Do not change expectations to obtain a pass, bypass a gate, waive evidence, infer an ANR fix, or continue in the background.
