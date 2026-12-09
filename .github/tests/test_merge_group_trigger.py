"""CI workflows must not carry retired `merge_group` triggers (CHE-11765)."""

from pathlib import Path
import re
import unittest

REQUIRED = ["ci.yml", "ci-policy.yml"]


def trigger_block(text):
    match = re.search(r"^on:\n((?:[ \t]+.*\n|\n)+)", text, re.M)
    return match.group(1) if match else ""


class MergeGroupTriggerTest(unittest.TestCase):
    def test_workflows_have_no_merge_group_trigger(self):
        for name in REQUIRED:
            with self.subTest(workflow=name):
                text = Path(".github/workflows", name).read_text()
                self.assertNotRegex(
                    trigger_block(text),
                    r"(?m)^  merge_group:",
                    f"{name}: retired merge_group trigger still present",
                )


if __name__ == "__main__":
    unittest.main()
