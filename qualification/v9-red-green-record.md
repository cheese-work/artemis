## v9 regression evidence

The fixed entry was run as `python3 -u tests/unit/config/test_sa004_e1a_candidate_v9.py` and printed `E1a v9 adapter regression checks passed` (exit 0). It includes red conditions for duplicate release, missing Running-to-Complete handover, empty per-checkpoint lifecycle counters, remote clock-sample gaps, static CLI instruction, malformed artifacts and the inherited v8 cases.

The v8 pre-fix revision is `4e506bd66e689dac5e7940f2eae7d5f8e3eb66b0`. The initial v9 test-first run failed at `manifest_incomplete` because the v9 fixture schema was not yet accepted by the copied adapter; that output is not evidence for a behavior regression. A clean, behavior-specific pre-fix red run against the v8 adapter was not retained. Reviewers' partial reverted-hunk evidence is not represented as a v9 author run.

No CLI or runner/import command was invoked. The journey now directs static source inspection and preserves the pinned `--standalone` command requirement. Native Checker, journey, device, APK, comparator/probe build and supervisor behavior remain NOT-RUN.
