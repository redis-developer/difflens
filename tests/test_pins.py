"""Release invariants shared by every consumer."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


class Pins(unittest.TestCase):
    def test_installation_examples_match_the_workflows(self):
        readme = (ROOT / "README.md").read_text()
        for file, name in (
            ("collect.yml", "DiffLens Collection"),
            ("review.yml", "DiffLens Review"),
        ):
            self.assertIn(f"name: {name}", (WORKFLOWS / file).read_text().splitlines())
            self.assertIn(f"name: {name}", readme.splitlines())
            self.assertIn(
                f"uses: redis-developer/difflens/.github/workflows/{file}@FULL_COMMIT_SHA", readme
            )
        self.assertIn('workflows: ["DiffLens Collection"]', readme)

    def test_actions_follow_the_running_workflow_or_pin_a_full_sha(self):
        self.assertIn("name: DiffLens", (ROOT / "action.yml").read_text().splitlines())
        for workflow in WORKFLOWS.glob("*.yml"):
            actions = re.findall(r"\buses: (\S+)", workflow.read_text())
            for action in actions:
                if action != "$/":
                    self.assertRegex(action, r"^actions/[\w-]+@[a-f0-9]{40}$")

    def test_shared_release(self):
        collect = (WORKFLOWS / "collect.yml").read_text()
        review = (WORKFLOWS / "review.yml").read_text()
        self.assertIn("name: DiffLens Tests", (WORKFLOWS / "tests.yml").read_text().splitlines())
        self.assertEqual(collect.count("uses: $/\n"), 2)
        self.assertEqual(review.count("uses: $/\n"), 3)
        self.assertIn("github.run_attempt != '1'", collect)
        self.assertIn("stage: preflight", collect)
        self.assertIn("name: difflens-report", collect)
        self.assertIn("group: difflens-review-pr-${{ matrix.pr }}", review)
        self.assertIn("queue: max", review)
        self.assertIn("DIFFLENS_PR: ${{ matrix.pr }}", review)
        self.assertIn("path: ${{ runner.temp }}/difflens-state/state.json", review)
        self.assertIn("github.event.issue.number", review)
        self.assertNotIn("issues: write", review)
        self.assertEqual((collect + review).count("retention-days: 30"), 2)
