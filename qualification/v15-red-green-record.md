# V15 red and fixed regression record

## Binding

The test-only revision is `666223aefa1412fd6f86b6ffba3bb945ace06805`. It contains the v15 regression and versioned adapter copy before the boundary-host coverage correction. The committed baseline test returned `h2_transition_hosts_incomplete` with declared hosts `host-a,host-z` and observed host `host-a` on the Ready→Running overlap probe. The fixed candidate is recorded by the final v15 commit and receipt. No runner, device, APK, or ADB command was used.

## Intended behavior red and fixed green

| Probe | Test-only red | Fixed v15 result |
| --- | --- | --- |
| One Ready→Running crossing host overlaps a Ready-only host for 400 ms | Exit 2 `h2_transition_hosts_incomplete`; observed host set omitted the same-stage overlap participant | Exit 2 `h2_transition_overlap_overrun`, measured 400 ms, maximum 350 ms, uncertainty 0 |
| Same Ready→Running shape, 1900 ms | Same intended coverage defect | Exit 2 `h2_transition_overlap_overrun`, measured 1900 ms, maximum 350 ms, uncertainty 0 |
| Complete→rerun crossing host overlaps a Complete-only host, 400 and 1900 ms | Test-only revision had no coverage assertion for the opposite host ordering | Fixed regression requires overlap overrun with the exact measurement |
| Gap 340 ms, uncertainty 10 ms | N/A | Exit 0 at the adjusted maximum 340 ms |
| Gap 341 ms, uncertainty 10 ms | N/A | Exit 2 `h2_transition_window_overrun`, measured 341, maximum 340, uncertainty 10 |
| Boundary overlap 340 ms, uncertainty 10 ms | N/A | Exit 0 at the adjusted maximum 340 ms |
| Boundary overlap 341 ms, uncertainty 10 ms | N/A | Exit 2 `h2_transition_overlap_overrun`, measured 341, maximum 340, uncertainty 10 |
| Unrelated same-stage Ready overlap without a boundary handover | V15 regression proves complete stable ownership is rejected with overlap measured 0 | Same-stage overlap remains excluded; no new timing gate |

The fixed behavior checks passed through the standalone regression entry. The v15 correction adds boundary-overlap participants to the required declared host set before host-set validation. The 350 ms protocol bound plus uncertainty remains the only timing limit.

## Scratch mutant reds

The scratch adapter was restored after each check. The production receipt pin guard was not weakened.

| Mutation | Intended regression response | Observation |
| --- | --- | --- |
| Require both hosts to cross a stage instead of either | Boundary-overlap test fails because measured overlap becomes 0 and the declaration comparison reports mismatch | Killed for intended boundary-overlap measurement |
| Remove uncertainty subtraction from the gap bound | 341 ms at uncertainty 10 returns exit 0 `complete_measurement` | Killed by the expected exit-2 reason and measurement assertion |

The focused tests also retain measured 400/1900 ms values and 340/341 ms uncertainty boundaries. These two mutants are a focused sample, not complete guard coverage.
