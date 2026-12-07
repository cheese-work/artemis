# CHE-11283 native ad parity testcase

This is a device-free authoring candidate. Its receipt is
`qualification/candidates/che11283_native_ad_parity.v1.json`. It is
provisional and execution remains NOT-RUN. Two independent non-author reviews
must accept the same receipt and journey digests before execution. The Android
authority must separately record a fresh exclusive admission, exact serial,
executor run, permitted actions, evidence destination, cleanup owner, and
owned lease before any device command.

## Pinned inputs

- Runner repository: `https://github.com/cheese-work/artemis`.
- Runner commit: `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Runner assertion exit: `artemis/interfaces/cli/assertion_exit.py`.
- Runner CLI contract: `artemis/interfaces/cli/commands/run.py`.
- Native assertion semantics: `artemis/agents/checker/checker.json`.
- App repository: `https://github.com/tevo-studio/sa004-vpn`.
- Base source: `release/1.1.2` at `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Fixed source: `8b58cd992a1f5a9c71092a503cb0b5cf02cdc6f0`.
- Variant: `adsTestDebug` for both builds.
- Base APK SHA-256: `13d56b771c9c3d09972ab7bce9be972be152fb06d2dbffa23a633d2713e70afb`.
- Fix APK SHA-256: `158e2416bfa8689392e3301ab9cb5be404ffb2de28be3db38a47b25614c11772`.
- Preserved APK receipt: issue comment `01a24ee1-604c-79cf-aa05-4976ab573127`.
- Supported ABIs: `arm64-v8a`, `armeabi-v7a`; the preserved receipt says the
  X99 x86_64 AVD without ARM translation does not fit these APKs.
- Required native slot: `native_language_1_2_new`.
- Intended physical target: Galaxy S9 SM-G965F, API 28, serial
  `2285349f38057ece`, host `congvc-X99`. This pins expected target identity;
  the executor must verify live admitted identity before use.

## Admission and fixture setup

1. Do not execute until both independent non-author reviews accept the exact
   receipt and journey digests, and Sol records a fresh issue/serial/run/window
   exclusive claim and run-owned lease. A window or inventory readback alone
   does not grant device access. Do not hold a lease while waiting for reviews.
2. Require the Android authority's exact serial and permitted actions. Verify
   the live target is the admitted S9 before any device command. Never use an
   AVD substitute, another serial, another run's binding, or a quarantined
   lease. Do not reset shared ADB.
3. Retrieve only the two preserved APKs named above. Verify both SHA-256 values
   before the first run and again before each build's clean rerun. If either
   APK is missing or mismatched, stop; do not rebuild or substitute it.
4. Use distinct fresh UUIDv4 session/run IDs and evidence directories for
   every base and fix invocation. Keep the base and fix evidence separate.
5. Before each build, inspect only this app package on the admitted device.
   Clear only this package if installed, then install the matching verified
   APK. Do not read personal data or touch other packages or device settings.
6. Launch the ordinary app, complete legitimate consent and subscription
   state as needed, and navigate to the Language screen using the app UI.
   Do not use debug overrides, force ad callbacks, replace the ad unit, click
   an ad, or interact with any ad content.

The author performed no device, ADB, install, launch, provider, or Artemis
command. The executor must record the exact serial, run, timestamps, APK
hashes, app state, network state, assertion output and artifacts.

## Base run, then clean rerun

Use the base APK for two independent clean runs. At each run, trigger the
ordinary Language screen flow once and make the following assertions from
native evidence and visible UI evidence:

```text
The app reached the Language screen through the ordinary user flow.
The native ad slot native_language_1_2_new is visible in the viewport.
The real SDK onAdLoaded callback was emitted for native_language_1_2_new.
The callback and visible slot belong to the same base APK run.
```

On the first base attempt, also capture the actual native request type sent
for `native_language_1_2_new`, error code, error domain, error message,
`ResponseInfo`, and mediation adapter lines, whether the attempt loads or
fails. Preserve this first-base diagnostic set unchanged in the report.

Each base run passes only if every assertion has native checker evidence,
the actual SDK callback is present, and a screenshot or privacy-safe
accessibility hierarchy shows the slot. Missing evidence is inconclusive, not
a pass or an application failure. A load failure with complete evidence is a
FAIL for the base criterion and stops the comparison; do not relabel no-fill
as success.

## Fixed run, then clean rerun

Only after the base runs, use the fixed APK for two independent clean runs.
Repeat the same ordinary consent/subscription/network setup and UI route for
each invocation. Apply the same four assertions above, changing only the
build identity to the fixed APK. Require a real SDK `onAdLoaded` callback for
`native_language_1_2_new` and visible-slot evidence in both fix runs. Do not
change the testcase, ad request, slot, or assertion thresholds between builds.

Compare the base and fix runs using the exact observed request type, slot,
callback line, visible evidence, error fields, and `ResponseInfo`. A fix run
that does not load, omits the callback, or lacks visible-slot evidence is
FAIL or NOT-RUN according to whether execution completed with valid evidence.

## Deliberate negative control

After the positive runs, perform one separate negative-control invocation
against a clean run using the same reviewed runner and admitted device. Add
this deliberately false assertion while retaining the positive assertions:

```text
The Language screen title is exactly "This title is intentionally absent".
```

The native assertion result must record this one assertion as failed, emit
`ARTEMIS_ASSERTION_EXIT=1`, and exit exactly `1`. Any exit `0`, exit `2`,
missing marker, incomplete evidence, task/infrastructure error, or unrelated
assertion failure invalidates the negative control. Keep its artifacts
separate from positive runs.

## Runner and assertion rules

Use Artemis standalone Pro with native assertion exit enabled, the explicit
admitted device serial, locked app package
`com.evo.vpn.proxy.free.fast.secure`, the matching verified APK path, unique
session/run IDs, run-specific trace storage, and an explicit test name. The
runner source at the pinned commit defines the available invocation flags;
reviewers must check the exact command against that source before execution.
Do not use fake mode, a daemon worker, model-written pass summaries, or a
second assertion engine in place of native checker evidence.

An assertion passes only when its triggering UI action is established and
native checker output cites concrete evidence. Missing screenshots, callback
lines, `ResponseInfo`, request type, or checker records must remain
inconclusive or NOT-RUN. A completed assertion failure is a test failure;
incomplete evidence and runner errors are not successful negative controls.

## Evidence, report, and cleanup

Retain for each run: exact command; runner, receipt and journey revisions and
digests; app source/build identity; APK hash; device class and live serial;
run/session IDs and timestamps; stdout, stderr and exit status; native
assertion summary; trace bundle; callback lines; privacy-safe screenshot or
hierarchy; and first-base request/error/`ResponseInfo` diagnostics. Record
each case as PASS, FAIL, BLOCKED, or NOT-RUN and attach its artifacts.

Preserve evidence before cleanup. Stop only this run's Artemis process and
force-stop only the target app package on the admitted serial. Verify the app
process stopped and record release through the admitted route. Sol verifies
release before reuse. Expiry or quarantine is not release; if cleanup or
release is uncertain, keep the target unavailable and name the recovery
owner. Do not reset shared ADB or touch unrelated personal data.

This testcase contains no accepted execution evidence. Its author does not
approve the testcase or verify the later run. Artemis qualification remains
incomplete until the clean positive pass/rerun, intended negative-control
failure, artifacts, cleanup/release, and CHE-387 flake-baseline gate are
accepted by their assigned non-authors.
