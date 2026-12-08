# V14 red and fixed regression record

## Binding

Authoring slice: device-free, bounded v14 revision for CHE-11263. The test-first revision is `e14ae602058e129baf9fb085c30703ed1f608eef`; its regression entry targets the v13 adapter. The fixed candidate is the v14 adapter and regression entry in the final commit recorded by the receipt. No runner, device, APK or ADB command was used.

## Behavior red on v13

The new cases failed against v13 for intended measurement reasons:

| Case | V13 behavior | Intended finding |
| --- | --- | --- |
| Stable fixture Running-to-rerun handover | Declared 180 ms; v13 measured 0 and returned declaration mismatch | The fixture declaration did not match the required boundary measurement. |
| Ready-to-Complete skipped-stage gap | Exit 0, `complete_measurement`, declared 0 despite the observed empty slot | Endpoint tags skipped the required lifecycle boundary and hid the gap. |
| Running-to-rerun skipped-stage gap | Exit 0, `complete_measurement`, declared 0 despite the observed empty slot | Endpoint tags skipped the required lifecycle boundary and hid the gap. |
| Ready-to-Running overlap | Exit 0, `complete_measurement`, measured overlap 0 despite intersecting host lifetimes | Boundary-crossing overlap was omitted. |

These are red observations of the v13 adapter, not device execution evidence.

## Fixed v14 behavior

The full v14 standalone regression entry passed: `E1a v14 adapter regression checks passed`. It asserts the intended failure reason and retained measurement for the skipped-tag gaps and boundary overlap, keeps unrelated same-stage dwell excluded, checks the 350 ms bound and uncertainty diagnostics, and checks honest nested ownership remains accepted.

Three scratch mutations of the v14 union logic were separately exercised and each changed a valid nested observation into an unintended failure. The corresponding committed tests now preserve the intended behavior:

| Mutation | Mutant result | Fixed regression assertion |
| --- | --- | --- |
| Remove lifecycle-union host accumulation | `h2_transition_hosts_incomplete` | `test_h2_nested_boundary_union_retains_each_observed_host` and `test_h2_nested_outer_lifetime_bridges_inner_union_gap` |
| Sort occupied intervals by end before start | `h2_transition_hosts_incomplete` | `test_h2_nested_ready_host_union_survives_end_first_sorting` |
| Use the last interval end instead of union maximum | Declaration mismatch, measured 200 ms versus actual 50 ms | `test_h2_nested_outer_lifetime_bridges_inner_union_gap` |

Each mutation is killed by the intended host or measurement behavior. This is a focused set of three mutations, not the full v13 campaign rerun or a claim of complete guard coverage.

## Limits

Historical pre-v8 behavior red is unavailable. Direct-release red is inherited from v11. The v13 author campaign, equivalent/redundant triage outside the focused mutations, device qualification and E1a execution remain outside this evidence. E1a remains BLOCKED / NOT-RUN; no execution grant exists.
