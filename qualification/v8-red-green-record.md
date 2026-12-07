## v8 regression evidence

Pre-fix red was captured with v7 adapter behavior (`efb103f3e082fa460f3aed295ef9c2e09faec16e`) and the added v8 regression in its pre-fix working tree. Command: `python3 tests/unit/config/test_sa004_e1a_candidate_v8.py`. The assertion failed because the detach identity mismatch did not produce the required exit 2:

```text
  File "tests/unit/config/test_sa004_e1a_candidate_v8.py", line 721, in test_h2_detach_identity_mismatch_is_inconclusive
    assert invoke(root, files).returncode == 2
AssertionError
```

The fixed regression command `python3 tests/unit/config/test_sa004_e1a_candidate_v8.py` passed after the H2 identity, timing, H3 vocabulary, lifecycle-counter and fault-diagnostic changes. Exact output:

```text
E1a v8 adapter regression checks passed
```

The pre-fix failure is from an uncommitted working tree based on the v7 adapter; the final v8 commit will identify the fixed revision. This does not establish native Checker, journey, CI, device, APK or supervisor behavior.

The standalone help invocation accepted the required option set, but activated the local ADB endpoint as a side effect. No serial was selected and no device or testcase action followed.
