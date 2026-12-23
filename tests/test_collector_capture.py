"""Real merge commits and PR event files exercise the workflow entry point."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import collector


class CaptureTests(unittest.TestCase):
    def git(self, tree, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                self.root / tree,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.policy = self.root / "policy"
        self.base = self.root / "base"
        self.candidate = self.root / "candidate"
        self.output = self.root / "report"
        self.policy.mkdir()
        self.git("policy", "init", "-q", "-b", "main")
        (self.policy / ".github").mkdir()
        (self.policy / ".github/guardrails.json").write_text('{"deps":"guardrails/deps/run"}')
        run = self.policy / "guardrails/deps/run"
        run.parent.mkdir(parents=True)
        run.write_text(f"""#!{sys.executable}
import sys, json
from pathlib import Path
base, candidate, output = map(Path, sys.argv[1:])
before,after=( (tree/'pin').read_text() for tree in (base,candidate))
finding=dict(entity='dep',identity='x',action='modify',before=before,after=after)
diff = [finding] if before != after else []
result = 'needs_review' if diff else 'pass'
output.write_text(json.dumps(dict(name='deps',result=result,diff=diff)))
""")
        run.chmod(0o755)
        (self.policy / "pin").write_text("main")
        self.trusted = self.commit("policy")
        self.git(".", "clone", "-q", "policy", "base")
        (self.base / "pin").write_text("parent")
        (self.base / "guardrails/deps/run").write_text("#!/bin/sh\nexit 1\n")
        self.b = self.commit("base")
        self.git(".", "clone", "-q", "base", "candidate")
        (self.candidate / "pin").write_text("child")
        self.merge()

    def commit(self, tree):
        self.git(tree, "add", ".")
        self.git(tree, "commit", "-qm", "fixture")
        return self.git(tree, "rev-parse", "HEAD")

    def merge(self):
        self.h = self.commit("candidate")
        self.m = self.git(
            "candidate", "commit-tree", "HEAD^{tree}", "-p", self.b, "-p", self.h, "-m", "merge"
        )
        self.git("candidate", "checkout", "-q", self.m)
        self.pr = {
            "number": 17,
            "base": {"ref": "feature-A", "sha": self.b},
            "head": {"sha": self.h},
        }

    def invoke(self):
        (self.root / "event").write_text(
            json.dumps({"pull_request": self.pr, "action": "synchronize", "before": self.trusted})
        )
        env = dict(
            os.environ,
            GITHUB_REPOSITORY="example/project",
            GITHUB_EVENT_PATH="event",
            GITHUB_RUN_ID="12",
            GITHUB_RUN_ATTEMPT="2",
            GITHUB_SHA=self.m,
            GITHUB_OUTPUT="output",
        )
        return subprocess.run(
            [
                sys.executable,
                collector.__file__,
                "base",
                "candidate",
                "report",
                "--capture",
                "--policy",
                "policy",
            ],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_preview_uses_trusted_adapter_against_actual_parent_and_merge(self):
        res = self.invoke()
        self.assertEqual(res.returncode, 0, res.stderr)
        manifest = json.loads((self.output / "candidate.json").read_text())
        self.assertTrue(manifest.pop("toolchains")["deps"])
        self.assertEqual(
            manifest,
            dict(
                repo="example/project",
                run=12,
                attempt=2,
                pr=17,
                base_ref="feature-A",
                previous_head=self.trusted,
                policy=self.trusted,
                base=self.b,
                head=self.h,
                merge=self.m,
            ),
        )
        report = json.loads((self.output / "report.json").read_text())
        change = report["checks"][0]["diff"][0]
        self.assertEqual((change["before"], change["after"]), ("parent", "child"))
        self.assertEqual((self.root / "output").read_text().strip(), "preflight=false")

    def assert_preflight(self, path, expected):
        # Start from the base so this is the only change in the proposed merge.
        self.git("candidate", "checkout", "-q", self.b)
        changed = self.candidate / path
        changed.parent.mkdir(exist_ok=True)
        changed.write_text("v2")
        self.merge()
        res = self.invoke()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.root / "output").read_text().strip(), f"preflight={expected}")

    def test_helper_change_requires_preflight_in_separate_job(self):
        self.assert_preflight("guardrails/deps/dependency.lock", "true")

    def test_guardrail_test_change_requires_preflight(self):
        self.assert_preflight("guardrails/deps/test", "true")

    def test_matching_application_test_change_does_not_require_preflight(self):
        self.assert_preflight("tests/test_deps.py", "false")

    def test_wrong_parents_and_dirty_inputs_are_rejected_before_collection(self):
        self.pr["head"]["sha"] = self.b
        self.assertNotEqual(self.invoke().returncode, 0)
        self.pr["head"]["sha"] = self.h
        (self.candidate / "pin").write_text("uncommitted")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse((self.output / "candidate.json").exists())
        self.assertFalse((self.output / "report.json").exists())
