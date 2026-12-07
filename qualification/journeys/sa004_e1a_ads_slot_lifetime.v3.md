# CHE-11263 E1a probe v3 — ads slot lifetime

Change from v2: native run integrity and observation completeness are enforced separately from H1–H3 conclusions; the qualification negative control has an explicit token contract. This immutable authoring candidate remains provisional, BLOCKED / NOT-RUN, and device-free until both fresh non-author reviews PASS and Sol records live admission.

## Frozen inputs and limits

- Plan: CHE-11255 r2 SHA-256 `d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855`, comment `01a24a77-b641-78d2-9baa-c4fc8ffea0d6`.
- App: `tevo-studio/sa004-vpn`, `release/1.1.2`, `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Runner: `cheese-work/artemis`, `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Read-only library: mMonetize rc45 `40e6b6720702e6949e5b07db414a08dfea5d4b00`.
- No root, hidden APIs, new production telemetry, production edits before H1–H3, mMonetize edits, or Google demo unit in committed/release code. One X99 execution slice is capped at 40 minutes. Authoring authorizes no device, ADB, build, install, claim, lease, or testcase run.

## Exact runner and artifact contract

Create a fresh evidence directory per run at `CHE-11263/<run_id>/`. Capture source and candidate SHA-256 values before build or install. Capture the verified APK SHA-256 before install. Start privacy-safe capture, install only that APK, capture package/version/base APK identity, then launch. Any mismatch stops the run. The candidate/APK hashes, `session_id`, and `run_id` must match between the observation manifest and the artifact directory. The manifest records SHA-256 for `check_ledger.jsonl` and `run_outcome.json`; the adapter recomputes both before parsing. No artifact may be copied from another run.

Pinned command, executed only after admission and review:

```sh
timeout --signal=INT --kill-after=10s 40m env ARTEMIS_TRACES_DIR="$EVIDENCE/traces" DATA_ENGINE_DB_PATH="$EVIDENCE/data_engine.db" uv run artemis run --standalone --profile pro --assertion-exit --device-serial "$CLAIMED_SERIAL" --locked-app "$PACKAGE" --app-path "$VERIFIED_APK" --session-id "$SESSION_UUID" --run-id "$RUN_UUID" --traces-path "$EVIDENCE/traces" --test-name che11263-e1a-v3 "$EXACT_GOAL_TEXT"
```

Use the runner-produced `traces/<session_id>/check_ledger.jsonl` and `traces/<session_id>/run_outcome.json`. Verify that the runner completed and its exact native summary counters agree with the final ledger. Run the adapter with `--expect measurement`. The runner native exit and adapter exit must both be 0 for a valid complete measurement, both 1 for a completed assertion failure, or adapter 2 for any incomplete/invalid evidence; mismatches are BLOCKED / NOT-RUN pending diagnosis. Adapter exit 2 is evidence-integrity/incomplete, not a hypothesis result. The adapter validates `task_status=completed`, nonnegative integer counters, zero retired entries, final attempt, exact IDs, status vocabulary, complete manifest fields, file hashes, and matching run/candidate/APK identity. It returns JSON result plus status and never crashes on malformed input.

### Exact Checker goal text

Use this exact goal after all emitters and fixture are available. Checker must create exactly one `kind=assert` record per ID below, with `item_text` exactly equal to the ID, final-attempt status, and nonempty evidence that cites its artifact. Do not add, omit, rename, duplicate, or retire an ID. Diagnostic findings go in `hypothesis_results`, not in assertion status.

```text
Observe one loaded native ad slot without changing production behavior. Create exactly one Checker assertion for each ID below; use the ID as the complete item_text verbatim and include a concrete evidence reference. Do not create other assertions. E1A_H1_LISTENER_DELTA; E1A_H2_HOST_LIFETIME; E1A_H3_CALLBACK_BOUNDARY; E1A_CTL_H1_UNRELATED_UPDATE; E1A_CTL_H2_PARENT_TRANSITION; E1A_CTL_H3_BANDWIDTH_ONLY; E1A_CTL_H3_GENUINE_CHANGE.
On ConnectedResult, hold route, alias, variant, parent and loaded ad fixed. Apply exactly 10, then 100, then 1,000 unrelated duration/rate/state updates. Record ad, AndroidView and observer identities, bind/create/attach/detach/release counts, direct global-layout and scroll-listener counts, and parent ownership at every settled checkpoint. On SpeedResult, observe Ready, Running, Complete and one rerun using native_speed_new and the existing 350 ms AnimatedContent; capture outgoing/incoming host identity and parent ownership during transition. At NetworkChangeFilter, provide a bandwidth-only input, then genuine transport and validation/loss changes. Preserve signatures proving each input occurred; record filter result, downstream emission and visible state. Compare raw callbacks with the pinned isolated 1.1.0 comparator. Preserve consent and premium gates. Do not infer listener counts from bind counts or claim an ANR fix.
```

Adapter mapping: a complete measurement with all seven assertions `passed` returns native `passed` / exit 0, regardless of each H1–H3 hypothesis being `supported` or `rejected`. A complete, observed assertion that fails returns native `failed` / exit 1. An unavailable observation, blocked or NOT-RUN prerequisite, unchecked/inconclusive status, malformed evidence, inconsistent counter, or mismatch returns native `inconclusive` / exit 2. A rejected hypothesis is a valid diagnostic result when observations and controls are complete; it is not an assertion failure. Qualification negative control runs use `--expect negative-control --token E1A_CTL_H1_UNRELATED_UPDATE` plus the exact same candidate: exactly that named assertion must fail and the other six pass; this returns native failed / exit 1. Any other failed set, or any missing/incomplete evidence, returns exit 2.

## Observations, route and known blockers

Routes are `navigation/ConnectedDestination.kt` → `ConnectedResult` using `native_success_new.alias`, and `activity/SpeedPresentation.kt` → `SpeedResult` using `native_speed_new`. Stable visible route selectors and hierarchy signatures are not yet established. Do not guess labels or coordinates. H1 needs ordinary permitted listener-count emitters and a deterministic successful SDK-compatible loaded-ad fixture. H2 needs permitted host identity, attach/detach/release and parent-owner emitters. H3 needs callback signature, filter result, downstream/visible-state emitters and an isolated 1.1.0 raw-callback comparator. Any probe build must have a source diff and immutable APK hash, be reviewed before use, and remain local-debug-only. No such emitters, fixture, comparator or reviewed probe build is established here.

Each missing field remains BLOCKED / NOT-RUN, owner x99-codex-luna-2, until a device-free source preflight identifies a permitted emitter/input and documents its exact source/path, or records that none exists. H1 listener counts remain an explicit blocker. H2/H3 cannot pass without all required emitters. The 1.1.0 comparator is pinned by source commit and APK SHA before use; until identified, H3 remains blocked. No evidence waiver.

- H1: baseline after ad load and media bind settle; compare listener counts after 10/100/1,000 unrelated updates with identities fixed. Growth supports H1; flat counts reject H1. Bind growth alone proves nothing.
- H2: Ready → Running → Complete → rerun, record host identity/lifecycle/parent ownership and monotonic timestamps. During 350 ms transition capture both hosts. Recreate/overlapping ownership supports H2; stable ownership rejects H2. Clock correlation uncertainty above 50 ms makes H2 incomplete.
- H3: retain input signature showing only bandwidth changed, then transport and validation/loss changes. Record callback/filter/downstream/visible state on one clock and compare the pinned 1.1.0 raw callback in isolation. Missing bandwidth-only proof means control is incomplete.
- Controls: H1 unrelated updates prove exact stimulus count and fixed identities; H2 marks intended stage transitions separately from update churn; H3 bandwidth-only proves its input and captured filter/downstream outcome; H3 genuine-change proves propagation. A control without stimulus proof is incomplete.

## Evidence, setup, qualification and cleanup

Evidence directory contains `manifest.json`, `e1a_observation_manifest.json`, `check_ledger.jsonl`, `run_outcome.json`, source/candidate/APK hashes, install identity, capture, screenshots, hierarchy, callbacks, lifecycle, adapter result and cleanup. Observation manifest schema is `e1a-observation-v3`; it contains `complete`, exact seven `required_assertions`, one observed/blocked/not_run status and artifact reference per ID, all four identities (`session_id`, `run_id`, candidate SHA, APK SHA), ledger and outcome digests, and the three `hypothesis_results`. `complete=true` requires all fields and artifacts. Record device model/API/ABI, SDK compatibility, timestamps, command/stdout/stderr/exits, alias, fixture, values/units, and package identity. Resolve actual trace output path from runner output and verify files exist before capture stop.

Before any mutating run, verify registered unrestricted X99 phone grant, fresh dedicated executor, exact serial, CHE-9610 window ID/start/expiry in ICT, exclusive DLP-1 claim, owned lease and cleanup owner. Check model/API/ABI versus APK min/target SDK and native ABI. No AVD bypass. First-class qualification follows the reviewed route: separate clean representative pass and rerun, then deliberate failure using the token contract above; each run has fresh admission and cleanup. CHE-387 acceptance baseline remains separate.

Reset only package data after saving exact consent/premium state through the documented permitted mechanism; restore and verify those values and any changed network settings. If no permitted restore method exists, do not clear data; record a blocker. Stop owned processes/captures, remove only exact task-created temporary files, preserve evidence, and have Sol verify release. Uncertain cleanup keeps the phone unavailable with named recovery owner.

One 40-minute wall-clock slice: 0–5 preflight; 5–8 capture/install/launch; 8–16 H1; 16–24 H2; 24–31 H3/comparator; 31–35 ledger and adapter; 35–40 restore, cleanup, release verification and evidence. `timeout` enforces the cap. Qualification uses separate windows/runs and does not extend this slice. If prerequisites or required fields are missing, stop and record each exact field, owner and ending event. No background continuation.

## Exit state

E1a is BLOCKED / NOT-RUN. Stable selectors, fixture, H1/H2/H3 emitters, isolated pinned 1.1.0 comparator and any reviewed probe build remain blockers owned by x99-codex-luna-2. Two fresh independent non-author PASSes on this v3 and Sol's complete live phone admission are required before execution. Plan PASS, inventory readiness, receipt or phone visibility grants no access. Keep the plan r2/app/runner pins, role split and all limits. No production fix or ANR attribution follows from this diagnostic probe.
