"""Release invariants shared by every consumer."""

import re
import unittest
from pathlib import Path


class Pins(unittest.TestCase):
    def test_actions_follow_the_running_workflow_or_pin_a_full_sha(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue((root / "action.yml").is_file())
        for workflow in (root / ".github/workflows").glob("*.yml"):
            actions = re.findall(r"\buses: (\S+)", workflow.read_text())
            for action in actions:
                if action != "$/":
                    self.assertRegex(action, r"^actions/[\w-]+@[a-f0-9]{40}$")

    def test_shared_release(self):
        root = Path(__file__).resolve().parents[1] / ".github/workflows"
        collect = (root / "collect.yml").read_text()
        review = (root / "review.yml").read_text()
        self.assertEqual(collect.count("uses: $/\n"), 2)
        self.assertEqual(review.count("uses: $/\n"), 3)
        self.assertIn("github.run_attempt != '1'", collect)
        self.assertIn("stage: preflight", collect)
        self.assertIn("github.event.issue.number", review)
        self.assertNotIn("issues: write", review)
        self.assertEqual((collect + review).count("retention-days: 30"), 2)
