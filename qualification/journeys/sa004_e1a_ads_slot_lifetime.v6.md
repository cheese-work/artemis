# CHE-11263 E1a probe v6 — ads slot lifetime

This immutable candidate is provisional authoring. E1a remains BLOCKED / NOT-RUN. No device, ADB, APK build/install, claim, lease, Checker invocation or testcase execution is authorized by this revision.

## Pins and boundaries

- Plan r2: SHA-256 `d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855`, comment `01a24a77-b641-78d2-9baa-c4fc8ffea0d6`.
- App: `release/1.1.2` at `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Artemis runner: `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Read-only mMonetize rc45: `40e6b6720702e6949e5b07db414a08dfea5d4b00`.
- No root, hidden API bypass, new production telemetry, production edits before H1–H3, or demo native unit in committed/release code. X99 only.
- Measurement is one slice of at most 40 minutes, including setup, evidence, restore and cleanup. Qualification is a separate admitted run.

## Exact native goal

Run only after selectors, fixture and emitters are evidenced. Set each assertion's verdict as follows: `passed` means every listed observation is complete and its stimulus is proven; `failed` means complete observations contradict the stated procedure or control; `inconclusive` means any required field, stimulus, emitter or comparator is absent. A rejected H1/H2/H3 hypothesis is still a passed measurement assertion when the measurement is complete. Do not create verify items or planner-only items. Each native evidence field must equal `<observation artifact path>#sha256=<artifact SHA-256>`.

```text
Use exactly these seven assertions and no others. Each item_text is exactly its ID. Each verdict cites that ID's bound JSON artifact path and observed values using the required evidence string. Missing fields are inconclusive, never waived.

E1A_H1_LISTENER_DELTA: require the same nonempty loaded-ad, AndroidView and observer identities at settled checkpoints after 0, 10, 100 and 1,000 unrelated updates. Require direct global-layout and scroll-listener counts plus bind/create/attach/detach/release counters at every checkpoint. Pass when complete; fail only when identity changes, a required count is missing/unsettled, or the sequence is not exactly 0,10,100,1000. Derive H1 supported if a settled listener count increases; rejected if all listener counts are flat. A decrease is inconclusive. Lifecycle counters do not substitute for listener counts.
E1A_H2_HOST_LIFETIME: require ordered Ready, Running, Complete and rerun events, host/view/parent identity and ownership, attach/detach/release, both transition hosts, transition duration and measured overlap, and monotonic timestamps. Require paired host/device clock samples with finite uncertainty <=50 ms. Transition duration and overlap must each be <=350 ms. Pass when complete; fail only on a complete ownership/sequence violation. Derive H2 supported from recreated or overlapping host/view/parent ownership and rejected from stable ownership.
E1A_H3_CALLBACK_BOUNDARY: require callback signature, filter result, downstream emission and visible state for bandwidth-only, genuine transport and validation/loss inputs. Require the isolated pinned 1.1.0 raw-callback comparator hash and callback signature. Pass when complete; fail only when a complete observed ordering contradicts the preregistered boundary; otherwise inconclusive. Derive H3 from those measured values, never from a label.
E1A_CTL_H1_UNRELATED_UPDATE: require proof of exactly 10 updates and fixed route/ad/view/observer identities. Pass when those fields are complete and match; fail on complete mismatch; otherwise inconclusive.
E1A_CTL_H2_PARENT_TRANSITION: require the four ordered stages, both transition hosts, parent ownership at each stage and clock uncertainty <=50 ms. Pass when complete and consistent; fail on a complete ownership violation; otherwise inconclusive.
E1A_CTL_H3_BANDWIDTH_ONLY: require changed_fields exactly [bandwidth], a stimulus digest and signature, filter result, downstream emission and visible state. Pass when bandwidth is the only change, the filter ignores it, no downstream emission occurs and visible state is unchanged; fail on a complete contradictory observation; otherwise inconclusive.
E1A_CTL_H3_GENUINE_CHANGE: require independently captured transport and validation/loss signatures plus filter result, downstream emission and visible state. Pass when the filter accepts the genuine change, downstream emission occurs and visible state updates; fail on a complete contradictory result; otherwise inconclusive.

Keep route, alias, variant, parent, loaded ad, consent and premium state fixed. On ConnectedResult perform the unrelated-update sequence. On SpeedResult observe Ready -> Running -> Complete -> rerun, including both hosts during the existing 350 ms AnimatedContent transition. At NetworkChangeFilter apply bandwidth-only, then genuine transport and validation/loss changes. Preserve the input signatures and native artifacts. Do not claim an ANR fix.
```

## Measurement and fault modes

Measurement mode requires `--expect measurement`, omits `--token` and `--expected-fault-sha256`, and rejects a manifest fault object or qualification-only observation fields. A complete run may support or reject each hypothesis and still exit 0. Native and adapter exits are 0 for all complete measurement assertions passed, 1 for a complete assertion failure, and 2 for blocked, NOT-RUN, unchecked, inconclusive, malformed or inconsistent evidence.

Qualification negative control is separate from measurement. Before the run, the qualification sheet records purpose `qualification_deliberate_assertion_failure`, token `E1A_CTL_H1_UNRELATED_UPDATE`, and the exact 11-update stimulus script digest. The executor passes that digest independently as `--expected-fault-sha256`. The observation must bind that digest and record expected 10 / actual 11 updates. H1 listener checkpoints are collected before the injected extra control update; the fault therefore cannot turn positive H1 into a contradictory result. Exactly the named control assertion fails and the other six pass: exit 1 is the expected qualification result. Any different or additional failure, missing purpose/token/digest, measurement-mode fault field or changed H1 checkpoint returns exit 2. The external digest is compared by the adapter; Sol independently checks its source sheet and stimulus record.

## Evidence and native reconciliation

Create a new `CHE-11263/<run_id>/` evidence root. Independently pass session ID, run ID, receipt SHA-256 and verified APK SHA-256 to the adapter. Resolve the runner trace with the pinned `artemis.runtime.trace_store.get_existing_trace_dir(session_id)`; finalization renames the directory, so do not assume a bare session path. Preserve the resolved source directory, exact command, session, candidate/APK identities, runner trace archive digest, native ledger/outcome digests and copied artifact digests. Sol independently recomputes source trace provenance and the command/session binding against the resolved runner trace; the adapter checks copied bytes, confinement, manifest digests and row citations, but cannot authenticate who supplied its CLI expected values.

Invoke the pinned runner with `--assertion-exit --profile pro --device-serial "$CLAIMED_SERIAL" --locked-app "$PACKAGE" --app-path "$VERIFIED_APK" --session-id "$SESSION_UUID" --run-id "$RUN_UUID" --traces-path "$EVIDENCE/traces" --test-name che11263-e1a-v5 "$EXACT_GOAL_TEXT"`, with `ARTEMIS_TRACES_DIR` and `DATA_ENGINE_DB_PATH` rooted in evidence. Copy `check_ledger.jsonl` and `run_outcome.json` only from that resolved trace. The adapter reconciles native counts by exact `(kind,item_text)` across all rows and attempts: any assert failure is permanent, verify uses its latest substantive result, unchecked remains counted, retired and unrelated planner rows are rejected. These rules mirror `artemis.graph.checkpoints.resolve_item_status` and `compute_test_summary`; real Checker compatibility remains NOT-RUN.

Run the adapter with explicit external identities and the independently pinned comparator hash:

```sh
uv run python qualification/tools/e1a_ledger_exit_v6.py --ledger "$EVIDENCE/check_ledger.jsonl" --run-outcome "$EVIDENCE/run_outcome.json" --observation-manifest "$EVIDENCE/e1a_observation_manifest.json" --evidence-root "$EVIDENCE" --expected-session-id "$SESSION_UUID" --expected-run-id "$RUN_UUID" --expected-candidate-sha256 "$RECEIPT_SHA256" --expected-apk-sha256 "$APK_SHA256" --expected-comparator-sha256 "$COMPARATOR_SHA256" --expect measurement
```

For the separate qualification fault only, append `--expect negative-control --token E1A_CTL_H1_UNRELATED_UPDATE --expected-fault-sha256 "$FAULT_SHEET_SHA256"`. Never include those fields in measurement mode.

Manifest keys are closed-schema. Require exactly four identity fields, schema, mode, completeness, native digests, artifacts, observations, hypotheses and fault (null for measurement). Each observation artifact must be inside the evidence root, exist, match its SHA-256, embed all expected identities and contain the exact assertion ID and observation object. Every native assertion citation must equal that artifact path and digest. The adapter derives H1 from all settled checkpoint counts, H2 from ordered lifecycle/owner events and clock uncertainty, and H3 from callback/filter/downstream/visible state and pinned comparator evidence; manifest labels must equal the derived result. All four controls have required fields. Missing fields remain inconclusive.

## Time, setup and cleanup

The intended production supervisor is one foreground shell process launched at slice start under an outer `timeout --signal=KILL 40m`; it writes monotonic start/deadline, passes remaining seconds to each child, checks the deadline before each phase, stops new work at minute 37, measurement at minute 38, and uses minutes 38–40 for restoration, capture shutdown and release evidence. A hard kill or incomplete cleanup leaves the target unavailable with a named recovery owner. No such supervisor is implemented or executed in this candidate; supervisor enforcement is NOT-RUN and must be supplied and reviewed before admission.

Hash candidate, source and APK before installation; start privacy-safe capture; install only the verified APK; verify package/version/base APK; then launch. Use only the approved deterministic successful-ad fixture and stable selectors. Preserve and restore consent, premium and network settings through documented permitted methods; if no restore method exists, do not clear data. Stop owned processes/capture and provide Sol cleanup evidence. Never reset shared ADB, take a quarantine lease, or rely on TTL release.

Stable route selectors for `ConnectedResult` and `SpeedResult`, deterministic ad fixture, H1 direct listener-count emitter, H2 lifecycle/parent/host emitter, H3 callback/filter/downstream/visible-state emitter, and isolated pinned 1.1.0 comparator/probe build remain BLOCKED / NOT-RUN. Owner for each is x99-codex-luna-2. Ending event: device-free source preflight records the permitted source, field and exact emitter plus fixture/comparator hashes, or records that none exists. Missing emitters are never a waiver.

## Independent gates and exit state

Two fresh independent non-author reviews must PASS this exact v6. Sol owns review routing, live admission, exclusive DLP-1 claim, owned lease and cleanup verification. Execution additionally requires fresh inventory, a fresh dedicated X99 Luna run, CHE-9610 window bindings, class qualification, applicable CHE-387 baseline and Cheese's applicable final review. No earlier review or executor binding transfers to v6. E1a remains BLOCKED / NOT-RUN. No device, ADB, APK build/install, claim, lease, Checker or Artemis E2E was run while authoring this revision.
