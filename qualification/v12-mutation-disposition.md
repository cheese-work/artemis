# E1a v12 mutation disposition

Candidate: this file is included in the v12 author evidence; bind final rows to the final commit and four artifact hashes before review.

| Guard family | v12 evidence | Mutation disposition |
| --- | --- | --- |
| Ready-to-Rerun lifetime coverage | Regression asserts `h2_transition_hosts_incomplete` with observed hosts; honest declaration asserts `h2_transition_overlap_overrun` and `measured_ms=1900`. Red returned exit 0 / `complete_measurement`; fixed regression passes. | Targeted behavior red/green observed; individual mutant run NOT-RUN. |
| Adjacent occupied-union gap | Three-host chain asserts complete measurement at 50 ms; red measured 175 ms and reported declaration mismatch. | Targeted behavior red/green observed; individual mutant run NOT-RUN. |
| CTL_H2 complete contradiction | Stable ownership with `expected_parent_change=true` asserts exit 1, intended failed assertion, and native failure reason. | Targeted negative-control behavior asserted; independent mutant run NOT-RUN. |
| Clock uncertainty, endpoint bracketing, timing equality and types | Existing v11-derived regression cases retained under v12. | Mutation run NOT-RUN; surviving guards are not claimed covered. |
| Host identity, lifecycle ordering, stale/duplicate release and missing stages | Existing v11-derived cases retained; new spanning-host case added. | Mutation run NOT-RUN; equivalent mutants not assessed. |
| H1 settled checkpoints, listener/counter types and identity | Existing v11-derived regression cases retained. | Mutation run NOT-RUN. |
| H3 vocabulary, signatures and comparator pin | Existing v11-derived regression cases retained. | Mutation run NOT-RUN. |
| Artifact confinement/digests, manifest schema, native counters/retired items, fault/stimulus and exact failure sets | Existing v11-derived regression cases retained. | Mutation run NOT-RUN. |

The v11 campaign remains 26/94 killed; the reviewers did not triage equivalent mutants. V10 campaigns remain separate at 11/45 and 12/49. These results do not transfer to v12. Historical pre-v8 behavior red remains unavailable. No exhaustive v12 mutation score is claimed.
