# V15 bounded author slice

## Outcome
Add revision-bound tests that distinguish required boundary overlap from unrelated same-stage dwell, exercise gap and overlap bounds with clock uncertainty, and retain actual diagnostics. Correct mutation provenance and document unresolved families without weakening receipt pin validation. Change production adapter code only if a new intended-behavior test demonstrates a defect.

## Checks
- Run the v15 standalone adapter regression.
- Run scoped Ruff format/check on the changed Python regression.
- Validate the v15 receipt JSON and its committed-file digest pins.
- Run `git diff --check` and recompute all four committed artifact hashes.
- Inspect PR #358 once at the exact candidate head; do not poll CI.

## Pass/fail criteria
Pass requires both event orders for 400 ms and 1900 ms one-host boundary overlap to retain exit 2, the intended reason, and the actual measurement; same-stage dwell remains excluded; uncertainty-adjusted equality passes and one millisecond overrun exits 2 with measured/maximum/uncertainty fields. Receipt pin checks remain intact. Any unrun or non-discriminating guard family stays explicitly unresolved. No device, APK, ADB, or runner import/help/invocation.

## Evidence to retain
Keep the test-only red revision, exact commands and outputs, fixed green output, mutation matrix with per-campaign provenance, the two separate last-end measurement observations with fixture/command identity when available, exact commit and four blob hashes, and explicit non-run/admission blockers.
