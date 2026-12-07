# CHE-11263 E1a: ads slot lifetime probe

This immutable testcase defines one diagnostic slice of at most 40 minutes
after the admitted executor starts. It does not execute a device or authorize
one. Runtime execution stays BLOCKED / NOT-RUN until the exact revision has
two independent non-author review PASSes and Sol records the live phone
admission, executor binding, exclusive claim, lease, window, evidence
destination, cleanup owner, and policy reconciliation on CHE-11263.

## Frozen inputs

- Plan: CHE-11255 plan r2, SHA-256
  `d7e732ba1507a23fb27db7e43d833e8929428e5b55db462f1649d7e580ace855`.
- App source: `tevo-studio/sa004-vpn`, branch `release/1.1.2`, commit
  `81435a4cd07b250bb87145b87ea44f3cf41f91e0`.
- Read-only dependency reference: mMonetize rc45 commit
  `40e6b6720702e6949e5b07db414a08dfea5d4b00`.
- Runner: `cheese-work/artemis` commit
  `c84692c42b3fe87651a46bdffcaea157b826fc21`.
- Runtime APK digest, alias resolution, device class/API/ABI, serial, and
  runtime identity are recorded by the admitted executor before each run;
  this authoring revision supplies no APK digest or device identity.

## Limits and stop rules

Use one X99 slice, no longer than 40 minutes from executor start. Do not use
root, hidden-API bypass, new production telemetry, or production edits before
all H1–H3 measurements are complete. Do not edit the read-only mMonetize pin.
The Google demo native unit is local-debug-only and must never enter committed
code or a release artifact. Do not change expectations to obtain a pass.

The approved public/debug emitter for observer global-layout and scroll
listener counts is not established by this candidate. **H1 listener-count
assertion is BLOCKED / NOT-RUN. Owner: x99-codex-luna-2**, who must identify
and document a permitted emitter during source preflight. If no ordinary
local-debug emitter exists, keep the listener counts NOT-RUN and return the
prerequisite; do not inspect hidden internals or waive the evidence. Bind
counts alone do not establish listener accumulation. H2/H3 fields without an
observed permitted emitter also remain BLOCKED / NOT-RUN, with the missing
field and owner recorded in the run report.

## Evidence and capture order

1. Before any install, record and verify the app source SHA and the APK
   SHA-256. A missing or mismatched digest blocks the run.
2. Start the privacy-safe, run-scoped log and trace capture before install or
   app actions. Record capture start on the same monotonic clock used for
   taps, callbacks, and screenshots. Do not include personal data.
3. Install only the verified APK. Record package name, version, installed
   base APK path/digest when available, and install result. Then launch and
   record the process/package identity before beginning the measurement.
4. Keep one run-specific evidence directory. Retain source/probe/APK hashes,
   resolved ad alias, ad/view/observer identities when observable, bind,
   create, attach, detach and release counts, listener counts when observable,
   callback records, parent ownership, screenshots, trace/log capture, and
   exact terminal ledger. Missing mandatory fields are BLOCKED / NOT-RUN.
5. Stop capture after each observation window closes. Preserve raw evidence
   in CHE-11263 attachments under the admission grant. Remove only exact
   task-created temporary instrumentation/artifacts after retention; record
   cleanup and release evidence. Sol verifies device release.

## Measurement protocol

Keep the same loaded native ad, alias, route, variant, and parent fixed for
H1. Wait for `onAdLoaded` and initial media binding to settle; record the
baseline, then apply exactly 10, 100, and 1,000 unrelated duration/rate/state
updates. At every checkpoint record ad, AndroidView, and observer identity;
bind delta; create/attach/detach/release counts; available listener counts;
and whether any view has more than one simultaneous parent. Do not count
initial container/media binds as update-induced growth.

For H2, observe Ready → Running → Complete → rerun on `native_speed_new`.
Within each stable stage, record settled unrelated-update observations and
host identities/counts. During the existing 350 ms `AnimatedContent`
transition, record each old/new host's parent ownership and timestamped
attach/detach/release events. Do not insert one Android view into two parents,
change placement, or modify transition behavior.

For H3, compare identical bandwidth-only capability callbacks with genuine
transport/validation changes through the existing #486 filter boundary. Record
input callback signature, filter result, downstream emission, and visible
state with monotonic timestamps. A repeated callback may be prefetched before
the row tap. Correlate callback and screenshot using the same monotonic clock;
require the matching callback record to precede its paired screenshot, but
do not require it to occur after the tap. No callback before its screenshot,
missing correlation, or incomplete capture is NOT-RUN, never an absence pass.
This measurement can confirm the existing filter boundary only; it cannot
claim that the six ANRs are fixed.

## Required assertion ledger

The final native ledger must contain exactly these three positive assertions
and four control assertions, each exactly once with a terminal status. No
unknown, missing, duplicate, unchecked, or retired assertion is acceptable.

| ID | Kind | Required observation | Pass condition |
| --- | --- | --- | --- |
| E1A_H1_LISTENER_DELTA | positive | Baseline and 10/100/1,000-update bind and listener counts for the same observer | Directly observed listener deltas are complete and correlate with binding; otherwise BLOCKED / NOT-RUN, not inferred from binds |
| E1A_H2_HOST_LIFETIME | positive | Host identities and lifecycle counts through Ready/Running/Complete/rerun and transition overlap | Every phase and overlap has complete timestamped ownership evidence |
| E1A_H3_CALLBACK_BOUNDARY | positive | Identical bandwidth-only and genuine capability callback behavior | Identical callbacks are suppressed after the first and genuine transport/validation changes propagate |
| E1A_CTL_H1_UNRELATED_UPDATE | control | Unrelated updates with ad/route/parent held fixed | The same loaded ad/host is correlated; no state is inferred from bind count alone |
| E1A_CTL_H2_PARENT_TRANSITION | control | Intentional stage parent changes and transition overlap | Expected stage ownership is distinguished from unrelated-update churn |
| E1A_CTL_H3_BANDWIDTH_ONLY | control | Repeated identical bandwidth-only callback | No downstream emission after the initial matching callback |
| E1A_CTL_H3_GENUINE_CHANGE | control | Genuine transport or validation change | The matching downstream event and visible state change are observed |

For each assertion, record its status (`passed`, `failed`, `blocked`, or
`not_run`) and evidence references. A missing emitter or artifact is
`blocked`/`not_run`; it is never treated as a pass or evidence waiver. If a
measurement fails, preserve the observed failure and do not alter its
expected result.

## Bounded ending

At 40 minutes or earlier, stop owned capture/processes, restore changed
settings, verify cleanup/release, and write a result with candidate revision,
runner pin, APK/source hashes, exact assertion IDs and statuses, artifact
references, blocker field/owner, and ending event. If reviews, admission,
qualification, emitter, artifact, capture, or cleanup prerequisites are
missing, end BLOCKED / NOT-RUN. Do not continue in the background or infer an
ANR fix.
