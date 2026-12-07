Outcome: Freeze a device-free, provisional Artemis testcase candidate for CHE-11283 AC3. It must use the preserved base/fix `adsTestDebug` APKs and prove the same native slot `native_language_1_2_new` loads in both builds, with visible-slot evidence and first-base diagnostics.

Check: Review the Slice 3 APK/ABI receipts and pin their exact hashes; pin the Artemis runner commit and source interfaces; inspect the candidate and journey for correct build order, assertions, fixture/setup, run reporting, cleanup, privacy, and reviewer/executor role separation; compute final SHA-256 digests.

Pass criteria: The candidate names exact inputs and deterministic assertions, requires two independent reviews before execution, preserves the base failure diagnostics and both real `onAdLoaded` callbacks, includes visible evidence and first-run qualification/negative control/clean rerun gates, and explicitly records execution as NOT-RUN. It does not direct any device action before a fresh complete admission.

Fail criteria: Missing or mismatched APK identity/hash, unsupported runner flags, missing required callback or diagnostic evidence, implicit/mocked success, execution before reviews/admission, or any claim of accepted execution evidence.

Evidence to keep: The candidate JSON receipt, journey Markdown, this preflight record, source and receipt digests, `git diff --check` result, and final Git revision. No Artemis execution, ADB/device command, or application install is part of authoring verification.
