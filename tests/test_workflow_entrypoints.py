"""Workflow boundary tests with real step files and recorded-style GitHub payloads."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import review
import test_collector_capture as git_fixture
import test_flow as fixtures

ONE = [fixtures.result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
ROOT = Path(__file__).resolve().parents[1]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.flow = fixtures.FlowTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.api = self.flow.api
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.state = root / "difflens-state/state.json"
        self.event = root / "event"
        self.output = root / "output"
        os.environ.update(
            GITHUB_REPOSITORY=self.api.repo,
            RUNNER_TEMP=str(root),
            GITHUB_EVENT_PATH=str(self.event),
            GITHUB_OUTPUT=str(self.output),
            DIFFLENS_PR="1",
        )
        self.enterContext(patch.object(review, "GitHub", return_value=self.api))
        original = self.api.request

        def request(path, *args, **kwargs):
            if path == "":
                return {"default_branch": "main"}
            return original(path, *args, **kwargs)

        self.enterContext(patch.object(self.api, "request", side_effect=request))

    def start(self, event, run):
        os.environ.update(GITHUB_RUN_ID=str(run), GITHUB_EVENT_NAME=self.api.records[run]["event"])
        self.event.write_text(json.dumps({**event, "repository": self.api.repo_object}))
        self.state.unlink(missing_ok=True)
        self.output.write_text("")

    def click(self, note, choice="approve", who=fixtures.ADMIN, run=3):
        with patch.object(self.flow, "save_and_apply", side_effect=lambda _, ev: ev):
            return self.flow.choose(note, "api", choice, who, run)

    def prepare(self, event, run):
        self.start(event, run)
        review.main("prepare")
        if self.state.exists():
            self.assertEqual(self.output.read_text().strip(), f"state={fixtures.STATE_ARTIFACT}")
            self.api.save(
                run, fixtures.STATE_ARTIFACT, {"state.json": json.loads(self.state.read_text())}
            )
            return True
        return False

    def test_conflicting_choices_cannot_turn_green_after_a_bot_reset(self):
        note = self.flow.publish(ONE)["comment"]
        events = [self.click(note), self.click(note, "reject", fixtures.MAINTAINER, 4)]
        for idx in (1, 0):
            if self.prepare(events[idx], 3 + idx):
                review.main("apply")
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.assertNotIn("**Approved**", self.api.notes[note]["body"])

    def test_closed_pr_cannot_apply_approval_and_reopening_needs_fresh_review(self):
        note = self.flow.publish(ONE)["comment"]
        self.assertTrue(self.prepare(self.click(note), 3))
        self.api.pr["state"] = "closed"
        with self.assertRaises(ValueError):
            review.main("apply")
        self.api.records[3]["conclusion"] = "failure"
        self.api.pr["state"] = "open"
        fresh = self.flow.publish(ONE, 4)
        self.assertFalse(fresh["decisions"])
        self.assertNotEqual(fresh["comment"], note)

    def test_force_push_while_waiting_cannot_approve_either_revision(self):
        note = self.flow.publish(ONE)["comment"]
        self.assertTrue(self.prepare(self.click(note), 3))
        self.api.pr["head"]["sha"] = "rewritten"
        with self.assertRaises(ValueError):
            review.main("apply")
        self.assertIsNone(self.api.gate_status("rewritten"))
        self.assertEqual(self.api.gate_status("h")["state"], "pending")

    def test_editor_cannot_decide_under_another_pr_lock(self):
        note = self.flow.publish(ONE)["comment"]
        self.start(self.click(note), 3)
        os.environ["DIFFLENS_PR"] = "2"
        previous = self.api.statuses.copy()
        with self.assertRaisesRegex(ValueError, "Wrong PR lock"):
            review.main("prepare")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.output.read_text(), "")
        self.assertEqual(self.api.statuses, previous)

    def test_review_rerun_never_replays_an_edit(self):
        note = self.flow.publish(ONE)["comment"]
        self.start(self.click(note), 3)
        os.environ["GITHUB_RUN_ATTEMPT"] = "2"
        with self.assertRaises(ValueError):
            review.main("prepare")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_cancelled_before_or_after_upload_cannot_replace_previous_state(self):
        note = self.flow.publish(ONE)["comment"]
        for run, uploaded in ((3, False), (6, True)):
            self.start(self.click(note, run=run), run)
            review.main("prepare")
            self.assertTrue(self.state.is_file())
            if uploaded:
                self.api.save(
                    run, fixtures.STATE_ARTIFACT, {"state.json": json.loads(self.state.read_text())}
                )
            self.api.records[run]["conclusion"] = "cancelled"
            fresh = self.flow.publish(ONE, run + 1)
            self.assertFalse(fresh["decisions"])
            self.assertEqual(self.api.statuses[-1]["state"], "pending")
            note = fresh["comment"]

    def test_failed_comment_or_status_write_recovers_by_recollection(self):
        note = self.flow.publish(ONE)["comment"]
        for run, write in ((3, "PATCH"), (6, "POST")):
            self.assertTrue(self.prepare(self.click(note, run=run), run))
            previous = self.api.statuses[-1]
            original = self.api.request

            def unavailable(url, data=None, method="GET", fail=write, request=original):
                if method == fail:
                    raise TimeoutError("connection lost")
                return request(url, data, method)

            with (
                patch.object(self.api, "request", side_effect=unavailable),
                self.assertRaises(TimeoutError),
            ):
                review.main("apply")
            self.api.records[run]["conclusion"] = "failure"
            self.assertEqual(previous, self.api.statuses[-1])
            self.assertEqual(previous["state"], "pending")
            fresh = self.flow.publish(ONE, run + 1)
            self.assertFalse(fresh["decisions"])
            note = fresh["comment"]
        self.assertTrue(self.prepare(self.click(note, run=9), 9))
        review.main("apply")
        self.assertEqual(self.api.statuses[-1]["state"], "success")

    def test_deleted_active_snapshot_never_uses_an_older_approval(self):
        note = self.flow.publish(ONE)["comment"]
        self.flow.choose(note, "api", "approve", fixtures.ADMIN, 3)
        self.flow.publish([dict(r, result="pass", diff=[]) for r in ONE], 4)
        self.api.artifacts.pop()
        state = self.flow.publish(ONE, 6)
        self.assertFalse(state["decisions"])
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_role_revocation_between_prepare_and_apply_blocks_success(self):
        note = self.flow.publish(ONE)["comment"]
        self.assertTrue(self.prepare(self.click(note), 3))
        self.api.roles["owner"]["role_name"] = "triage"
        with self.assertRaises(ValueError):
            review.main("apply")
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_renamed_account_cannot_reuse_previous_login(self):
        note = self.flow.publish(ONE)["comment"]
        self.flow.choose(note, "api", "approve", fixtures.ADMIN, 3)
        self.api.roles["owner"]["user"] = dict(fixtures.ADMIN, login="renamed")
        self.assertFalse(self.flow.publish(ONE, 4)["decisions"])

    def test_fork_without_associations_routes_then_accepts_a_direct_edit(self):
        fork = {"id": 321, "owner": {"login": "fork-owner"}, "full_name": "fork-owner/project"}
        self.api.pr["head"]["repo"] = fork
        with patch.object(self.flow, "save_and_apply", side_effect=lambda _, ev: ev):
            event = self.flow.publish(ONE)
        self.api.records[1].update(head_repository=fork, pull_requests=[])
        self.start(event, 2)
        review.main("route")
        self.assertEqual(self.output.read_text().strip(), "prs=[1]")
        self.assertTrue(self.prepare(event, 2))
        review.main("apply")
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.assertEqual(len(self.api.notes), 1)
        note = next(iter(self.api.notes))
        self.assertTrue(self.prepare(self.click(note), 3))
        review.main("apply")
        self.assertEqual(self.api.statuses[-1]["state"], "success")

    def test_push_before_and_after_fresh_publication(self):
        clean = [dict(r, result="pass", diff=[]) for r in ONE]
        self.flow.publish(clean)
        self.api.live_base = "new-base"
        self.api.start_run(3, "review", "push", fixtures.BOT)
        self.start({"ref": "refs/heads/main"}, 3)
        review.main("route")
        self.assertEqual(self.output.read_text().strip(), "prs=[1]")
        review.main("prepare")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.api.pr["base"]["sha"] = "new-base"
        self.api.pr["merge_commit_sha"] = "new-merge"
        self.flow.publish(clean, 4)
        self.start({"ref": "refs/heads/main"}, 3)
        review.main("prepare")
        self.assertEqual(self.api.statuses[-1]["state"], "success")


class CompositeActionTests(unittest.TestCase):
    """Run action.yml shell commands locally. GitHub expressions are not emulated."""

    def test_bash_entrypoints_on_a_real_merge_and_local_gh(self):
        fixture = git_fixture.CaptureTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = fixture.root
        # A local gh command serves the single read-only GET used by route.
        gh = root / "gh"
        gh.write_text("""#!/bin/sh
test "$*" = 'api --include --method GET repos/example/project' || exit 1
printf 'HTTP/2.0 200 OK\\r\\n\\r\\n{"default_branch":"main"}'
""")
        gh.chmod(0o755)
        event = root / "event"
        output = root / "output"
        env = dict(
            os.environ,
            TOOL=str(ROOT),
            GITHUB_REPOSITORY="example/project",
            GITHUB_SHA=fixture.m,
            GITHUB_RUN_ID="42",
            GITHUB_RUN_ATTEMPT="1",
            GITHUB_EVENT_PATH=str(event),
            GITHUB_OUTPUT=str(output),
            PATH=os.pathsep.join([str(root), str(Path(sys.executable).parent), os.environ["PATH"]]),
        )
        runs = (ROOT / "action.yml").read_text().split("\n      run: ")[1:]
        collect, preflight, review_shell = runs

        def run(script, stage):
            shell = dedent(script[2:]) if script.startswith("|\n") else script.splitlines()[0]
            return subprocess.run(
                ["bash", "-eo", "pipefail", "-c", shell],
                cwd=root,
                env={**env, "STAGE": stage},
                capture_output=True,
                text=True,
                check=False,
            )

        event.write_text(json.dumps({"action": "opened", "pull_request": fixture.pr}))
        result = run(collect, "collect")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads((fixture.output / "candidate.json").read_text())["policy"], fixture.trusted
        )
        # The fixture's parent disables its adapter. Enforcing still used trusted code.
        self.assertNotEqual(run(preflight, "preflight").returncode, 0)
        unknown = run(review_shell, "unknown")
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("Unknown DiffLens stage", unknown.stderr)
        env["GITHUB_EVENT_NAME"] = "workflow_run"
        event.write_text(
            json.dumps(
                {
                    "repository": {"full_name": "example/project"},
                    "workflow_run": {"id": 41, "pull_requests": [{"number": 17}]},
                }
            )
        )
        result = run(review_shell, "route")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("prs=[17]", output.read_text())
