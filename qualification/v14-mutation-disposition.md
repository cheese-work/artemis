# V14 mutation disposition

Bound to the v14 receipt, adapter and regression hashes recorded in the immutable v14 receipt. This is a bounded disposition of the reported v13 survivor findings, not a full mutation campaign.

| Source finding or mutation | Source severity | V14 disposition | Evidence / limit |
| --- | --- | --- | --- |
| Sonnet V13-1: skipped endpoint-stage tags hide required handover gaps | Blocking | Addressed; intended behavior red on v13 and fixed green on v14 | Ready-to-Complete and Running-to-rerun gaps assert `h2_transition_window_overrun` with measured value; unrelated same-stage Ready dwell remains excluded. |
| Sonnet-200k V13-1: cross-boundary overlap omitted | Medium/nonblocking | Addressed; intended behavior red on v13 and fixed green on v14 | Ready-to-Running overlapping lifetimes assert `h2_transition_overlap_overrun` with retained measurement. Severity remains as signed. |
| Remove lifecycle-union host accumulation | Blocking regression concern | Killed for intended reason | Nested boundary test fails with `h2_transition_hosts_incomplete` under mutation; fixed test requires valid ownership measurement. |
| Sort lifecycle intervals by end before start | Blocking regression concern | Killed for intended reason | Nested end-first fixture fails with host-incomplete under mutation; fixed test expects complete measurement. |
| Replace maximum union end with last interval end | Blocking regression concern | Killed for intended measurement | Mutant measures 200 ms against the actual 50 ms declaration; fixed test requires exit 0 and `complete_measurement`. |
| Gap `max` to `min` mutation | Consequential v13 survivor | Intended discriminating test retained | `test_h2_largest_adjacent_union_gap_is_retained_not_minimum` checks `h2_transition_window_overrun` and the largest measured gap. |
| Remaining Sonnet v13 campaign survivors | Sonnet campaign: 119 total, 47 killed / 72 survived; ported 99: 32/67; boundary 20: 15/5; changed-from-v11 subset 13: 7/6 | Unresolved except the focused findings above | Counts are Sonnet's separate campaign and are not combined with Sonnet-200k's separate 37/0 sample. Not every survivor has an author-run intended-reason disposition. |
| Remaining uncertainty, clock, declaration, lifecycle/release, H1, H3, artifact, manifest/stimulus, native-counter and retired-item guard families | Mixed campaign/review concerns | Unresolved at this slice boundary | Existing regression cases remain in the v14 entry, but no full mutation campaign established their discrimination. A failure due only to schema, digest, unrelated guard or converted crash is not credited as intended behavior proof. |

The v14 focused regression and three nested scratch mutants are observed checks. No mutant score is asserted for v14 as a whole. Sonnet's blocking assessment of its v13 campaign and Sonnet-200k's medium/nonblocking assessment remain distinct signed findings; both fresh reviews are required on the final v14 hashes.
