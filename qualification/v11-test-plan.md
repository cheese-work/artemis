## v11 device-free test plan

Outcome: remove H2 false passes caused by fragmented overlap and hidden hosts; align ownership controls, lifecycle close/release semantics and diagnostics with the frozen plan. Preserve validation at evidence boundaries.

Checks: first run new adverse cases on the unchanged v10 adapter and save exact red outputs; then run the same cases after fixes. Cover contiguous pair overlap with unrelated boundaries and same-time close/reopen; every in-range host and three-host traces; close-at-detach gap timing; stable ownership and reachable CTL_H2 contradiction; H1 release counters; exact reasons and measurement diagnostics for clocks, bounds, identities and controls. Run the v11 regression entry, scoped Ruff format/lint, pytest collection where available, `git diff --check`, and exact-head CI read once without polling.

Pass criteria: no undeclared in-range host is silently ignored; each contiguous host-pair overlap is measured as a unioned interval; 350 ms plus clock uncertainty applies to every measured pair gap and overlap; unsupported or incomplete evidence exits 2 with measurements; complete control contradictions exit 1 with assertion details; all named lifecycle and counter invariants have reason-specific regressions. Preserve each red and green result and list any mutation guard without a discriminating regression as uncovered.

Evidence: test-only v11 revision and red output before adapter edits; fixed green output; v11 hashes and pin readback; formatter/lint/test/CI results; honest unresolved mutant, historical-v8, emitter and device limitations. Never invoke/import runner/CLI, access ADB/devices, build/install APK, execute Checker or journey.
