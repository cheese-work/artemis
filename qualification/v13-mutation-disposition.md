# V13 focused mutation disposition

Revision under review: v13 candidate at the commit containing this file. The scope is the demonstrated boundary omission and largest-union-gap correction. It is not a complete adapter mutation campaign.

| Guard / source finding | Probe or mutant | Intended evidence | Disposition |
| --- | --- | --- | --- |
| Adjacent-stage boundary gap; V12-2 | Ready→Running gap with stage endpoints | Exit 2 `h2_transition_window_overrun`, `measured_ms=4990`, maximum 350 ms, uncertainty 0; test-only v13 returned exit 0 `complete_measurement` | Fixed; test-only red and v13 green retained in `v13-red-green-record.md` |
| Adjacent-stage boundary gap; V12-2 | Complete→rerun gap with stage endpoints | Exit 2 `h2_transition_window_overrun`, `measured_ms=4900`, maximum 350 ms, uncertainty 0; test-only v13 returned exit 0 `complete_measurement` | Fixed; test-only red and v13 green retained in `v13-red-green-record.md` |
| Stage-local dwell exclusion; frozen-plan scope | 799 ms gap between two Ready lifetimes, followed by a 100 ms Complete→rerun handover | The Ready-only gap is excluded; measured union gap is 100 ms and the complete observation passes | Covered; adapter already scopes union intervals to Running→Complete, with adjacent boundary gaps added separately |
| Largest adjacent union gap; Sonnet B3 consequential survivor | `max(handover_windows)` mutated to `min(handover_windows)` on a 50/400 ms chain | Mutant returns measured 50 ms and declaration mismatch; fixed adapter retains 400 ms and reports the overrun | Fixed; mutant red and fixed full-entry green retained in `v13-red-green-record.md` |
| Host omission and adjacent occupied-interval pairing; Sonnet B1/B2 and Sonnet-200k V11-1/V11-2 | v12 reviewed probes and regression evidence | Lifetime intersection, declared host set, union gap, actual measurement and reason | Preserved from v12; no further adapter change in this slice |
| Other uncertainty, clock, lifecycle, H1/H3, artifact, manifest, fault, stimulus, exact failure-set, native counter and retired-item guards | No v13 full mutant campaign run | No current v13 intended-reason mutation evidence | Unresolved; full v13 campaign NOT-RUN, with prior separate campaigns unchanged and not combined |

This matrix does not claim broad guard coverage. Equivalent/redundant mutant triage for the Sonnet and Sonnet-200k v12 campaigns remains incomplete. Historical pre-v8 behavior red remains unavailable; direct-release red is inherited from v11.
