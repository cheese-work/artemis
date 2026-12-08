# V16 delivery evidence correction

This replacement corrects the repository attribution and mutant/checkpoint labels in attachment `01a25425-be1a-7218-bc20-a4c111e20769`. The earlier attachment is retained unchanged as historical evidence; it names `tevo-studio/sa004-vpn`, while the verified candidate and regression are in `cheese-work/artemis`.

## Bound candidate

PR #358, reviewed commit `e86ae89c2274a5d554d762fb9367fd6c0cc6a4c3`.

| Artifact | SHA-256 |
| --- | --- |
| Receipt | `f944239719ba1097f6cd09ffb2ab554219cd0e6041d9eb54b4cb34f1c69d66d7` |
| Journey | `fce5d9b19f215d95465662ab8e5372ce80b252ff0f7af9717437e8fcf7a7199b` |
| Adapter | `3ea24ded3ec921f8b6f1b747aaf067c39ad2e6840c4618f852c8fed545bb514c` |
| Regression | `62fe23d48bc7534055d2d1e82b0e91a58c72782499f427075bdec913ccea2d24` |

## Test evidence attribution

The documented fixed command is:

```text
python3 tests/unit/config/test_sa004_e1a_candidate_v16.py
```

Sonnet's signed v16 review reports this command printed `E1a v16 adapter regression checks passed`, exited 0, and passed all 51 checks. Both reviewers report 51 test definitions and 51 standalone references. The v15 baseline AST red at 47/51 was independently reproduced by the reviewers at `f52f4f5ce1617843514997160f80ad20ed0bf1a1`; the omitted functions are listed in `v16-red-green-record.md`. Checkpoint `532d1c4c998bc88dd5cd3e401e735b77c4e9780e` adds the receipt, journey, adapter and regression, so it is not a test-only commit. No separate test-only red SHA is claimed.

The two pair positions assert intended overlap behavior and 400/1900 ms measurements. The second pair position does not discriminate the necessary host-set contribution or boundary-loop guard. The literal scratch mutant `in_range_hosts.update((left_host,))` survives. Dropping the left host is a different mutant and is killed. Right-host-only, no-pair-update and left-crossing-only variants are also distinct. The disposition preserves unresolved survivors and does not claim a left-host-only kill.

Gap and overlap uncertainty evidence reports equality at 340 ms passing and 341 ms rejected with exit 2, measured 341 ms, maximum 340 ms and uncertainty 10 ms. Reviewers report intended-assertion kills when removing gap and overlap uncertainty subtraction in separate scratch mutations. This is not a full author mutation campaign. Same-stage dwell establishes timing exclusion only; host-set exclusion, strict zero-overlap, accepting extra declared hosts, and residual same-host predicates remain unresolved or reviewer-assessed as detailed in `v16-mutation-disposition.md`.

## CI

CI state for the resulting documentation-only commit is recorded in the delivery comment. The previous v15 Ruff failure was `ruff format --check .` on the retained v15 adapter at line 607. The v16 copy's formatting does not establish that the retained v15 file is fixed.

## Scope and limits

The four candidate blobs are unchanged by this documentation correction. The v16 signatures remain bound to `e86ae89c2274a5d554d762fb9367fd6c0cc6a4c3`; this correction does not claim signatures on its new full commit. E1a remains BLOCKED / NOT-RUN, with no execution grant. H1/H2 emitters and the other selectors, fixture, H3 emitter, comparator/probe, supervisor and live admission prerequisites remain unresolved. No device, ADB, APK, runner command, fixture/probe/supervisor implementation, app change or library change occurred.
