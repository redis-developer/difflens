"""Exercise the collector → PR comment → edit → commit-status path against GitHub fixtures."""

import base64
import json
import os
import unittest
from copy import deepcopy
from functools import partial
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import review
from decisions import APPROVE_ALL, render
from github_api import GitHub, NotFound, TemporaryError
from review import apply, edit, publish


def user(login, number):
    return {"login": login, "id": number, "type": "User"}


ADMIN = user("owner", 80)
MAINTAINER = user("other", 81)
WRITER = user("writer", 82)
BOT = {"id": 41898282, "type": "Bot", "login": "github-actions[bot]"}
REGISTRY = {"dependencies": "guards/dependencies", "api": "guards/api"}
STATE_ARTIFACT = "difflens-state-1"


def result(name):
    return {
        "name": name,
        "result": "needs_review",
        "diff": [
            {
                "entity": "item",
                "identity": name,
                "action": "modify",
                "before": "old",
                "after": "new",
            }
        ],
    }


class GitHubRecords(GitHub):
    """Only the network layer is simulated; immutable artifacts return fresh JSON on every read."""

    repo = "example/project"
    default_branch = "main"

    def __init__(self):
        super().__init__(self.repo)
        self.records = {}
        self.run_errors = {}
        self.trees = {}
        self.policy = None
        self.runtimes = {}
        self.files = {}
        self.artifacts = []
        self.notes = {}
        self.statuses = []
        self.repo_object = {"id": 42, "full_name": self.repo, "owner": {"login": "example"}}
        self.pr = {
            "number": 1,
            "state": "open",
            "base": {"sha": "b", "ref": "main", "repo": self.repo_object},
            "head": {"sha": "h", "repo": self.repo_object},
            "merge_commit_sha": "m",
        }
        self.roles = {
            actor["login"]: {"user": actor, "role_name": role}
            for actor, role in ((ADMIN, "admin"), (MAINTAINER, "maintain"), (WRITER, "write"))
        }

    def run(self, number):
        if number in self.run_errors:
            raise self.run_errors[number]
        return deepcopy(self.records[number])

    def file(self, path, ref):
        if path == ".github/guardrails.json":
            return {"content": base64.b64encode(json.dumps(REGISTRY).encode()).decode()}
        return {"sha": path}

    def artifact(self, artifact, name):
        return deepcopy(self.files[artifact["id"]][name])

    def save(self, run, name, files):
        ident = 10 + len(self.artifacts)
        self.artifacts.append(
            {
                "id": ident,
                "name": name,
                "created_at": f"2025-01-01T00:00:{len(self.artifacts):02d}Z",
                "expired": False,
                "workflow_run": {"id": run},
            }
        )
        self.files[ident] = deepcopy(files)

    def request(self, url, data=None, method="GET"):
        parsed = urlsplit(url)
        path, params = parsed.path, parse_qs(parsed.query)
        if path.startswith("git/trees/"):
            return {
                "truncated": False,
                "tree": [
                    {"path": file, "sha": self.trees.get(file, file)}
                    for file in {review.COLLECT, *REGISTRY.values(), *self.trees}
                ],
            }
        if path == "pulls":
            return [deepcopy(self.pr)]
        if path == "pulls/1":
            return deepcopy(self.pr)
        if path.startswith("git/ref/heads/") and path != "git/ref/heads/main":
            return {"object": {"sha": self.pr["base"]["sha"]}}
        if path == "git/ref/heads/main":
            return {
                "object": {"sha": getattr(self, "live_base", self.policy or self.pr["base"]["sha"])}
            }
        if path == f"git/commits/{self.pr['merge_commit_sha']}":
            return {"parents": [{"sha": self.pr[key]["sha"]} for key in ("base", "head")]}
        if path == "actions/workflows/collect.yml/runs":
            items = [
                r
                for r in self.records.values()
                if r["event"] == "pull_request" and r["head_sha"] == params["head_sha"][0]
            ]
            return {"total_count": len(items), "workflow_runs": items}
        if path.startswith("actions/") and path.endswith("/artifacts"):
            artifacts = [a for a in self.artifacts if a["name"] == params["name"][0]]
            if path.startswith("actions/runs/"):
                number = int(path.split("/")[2])
                artifacts = [a for a in artifacts if a["workflow_run"]["id"] == number]
            return {"total_count": len(artifacts), "artifacts": list(reversed(artifacts))}
        if path == "issues/1/comments" and method == "POST":
            ident = 100 + len(self.notes)
            self.notes[ident] = {
                "id": ident,
                "user": BOT,
                "body": data["body"],
                "updated_at": "now",
                "issue_url": f"https://api.github.com/repos/{self.repo}/issues/1",
            }
            return deepcopy(self.notes[ident])
        if path.startswith("issues/comments/"):
            note = self.notes[int(path.rsplit("/", 1)[1])]
            if method == "PATCH":
                note["body"] = data["body"]
            return deepcopy(note)
        if path.startswith("collaborators/"):
            return self.roles[path.split("/")[1]]
        if path.startswith("statuses/") and method == "POST":
            self.statuses.append({**data, "sha": path.split("/")[1], "creator": BOT})
            return deepcopy(self.statuses[-1])
        if path.endswith("/statuses"):
            return [
                status for status in reversed(self.statuses) if status["sha"] == path.split("/")[1]
            ]
        raise AssertionError(("Unexpected GitHub request", method, url))

    def start_run(self, number, workflow, event, actor):
        os.environ["GITHUB_RUN_ID"] = str(number)
        self.records[number] = {
            "id": number,
            "event": event,
            "path": f".github/workflows/{workflow}.yml",
            "head_sha": self.pr["head"]["sha"] if event == "pull_request" else "default",
            "head_branch": "feature" if event == "pull_request" else self.default_branch,
            "run_number": number,
            "head_repository": self.repo_object,
            "repository": self.repo_object,
            "actor": actor,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        }


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.api = GitHubRecords()
        env = patch.dict(os.environ, {"GITHUB_SHA": "default", "GITHUB_RUN_ATTEMPT": "1"})
        env.start()
        self.addCleanup(env.stop)

    def publish(self, rows, run=1):
        api = self.api
        api.start_run(run, "collect", "pull_request", WRITER)
        manifest = {
            "repo": api.repo,
            "pr": 1,
            "run": run,
            "base": api.pr["base"]["sha"],
            "base_ref": api.pr["base"]["ref"],
            "attempt": 1,
            "policy": api.policy or api.pr["base"]["sha"],
            "toolchains": {n: api.runtimes.get(n, "python-3.14") for n in REGISTRY},
            "previous_head": getattr(self, "previous", None)
            if getattr(self, "previous", None) != api.pr["head"]["sha"]
            else None,
            "head": api.pr["head"]["sha"],
            "merge": api.pr["merge_commit_sha"],
        }
        self.previous = api.pr["head"]["sha"]
        api.save(
            run, "difflens-report", {"candidate.json": manifest, "report.json": {"checks": rows}}
        )
        api.start_run(run + 1, "review", "workflow_run", BOT)
        return self.save_and_apply(
            partial(publish, locked_pr=api.pr["number"]), {"workflow_run": {"id": run}}
        )

    def save_and_apply(self, prepare, event):
        state = prepare(self.api, event)
        if state:
            self.api.save(int(os.environ["GITHUB_RUN_ID"]), STATE_ARTIFACT, {"state.json": state})
            apply(self.api, state, event)
        return state

    def choose(self, note_id, name, choice, actor, run):
        return self.tick(note_id, f"- [ ] {choice.capitalize()} `{name}`", actor, run)

    def bulk(self, note, run, actor=ADMIN):
        return self.tick(note, APPROVE_ALL, actor, run)

    def tick(self, note_id, unchecked, actor, run):
        api = self.api
        api.start_run(run, "review", "issue_comment", actor)
        note = api.notes[note_id]
        before = note["body"]
        self.assertIn(unchecked, before)
        note.update(
            body=before.replace(unchecked, unchecked.replace("[ ]", "[x]")), updated_at=str(run)
        )
        event = {
            "action": "edited",
            "sender": actor,
            "issue": {"pull_request": {}, "number": 1, "url": note["issue_url"]},
            "comment": deepcopy(note),
            "changes": {"body": {"from": before}},
            "repository": api.repo_object,
        }
        return self.save_and_apply(edit, event)

    def test_same_run_failed_retry_cannot_be_approved(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        self.api.records[1].update(run_attempt=2, conclusion="failure")
        self.api.start_run(3, "review", "workflow_run", BOT)
        with self.assertRaises(ValueError):
            publish(self.api, {"workflow_run": {"id": 1}}, locked_pr=1)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.choose(note, "api", "approve", ADMIN, 4)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")

    def test_same_head_on_another_branch_revokes_previous_green(self):
        clean = [{"name": name, "result": "pass", "diff": []} for name in REGISTRY]
        self.publish(clean)
        self.api.pr["head"]["ref"] = "feature"
        other = deepcopy(self.api.pr)
        other["number"] = 2
        other["head"]["ref"] = "parallel"
        original = self.api.request

        def list_pulls(url, *args, **kwargs):
            parsed = urlsplit(url)
            if parsed.path == "pulls":
                query = parse_qs(parsed.query)
                return [self.api.pr] if "head" in query else [self.api.pr, other]
            return original(url, *args, **kwargs)

        with patch.object(self.api, "request", side_effect=list_pulls):
            self.publish(clean, run=3)
            self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.publish(clean, run=5)
        self.assertEqual(self.api.statuses[-1]["state"], "success")

    def test_temporary_permission_error_never_revokes_prior_receipt(self):
        state = self.publish([result(name) for name in REGISTRY])
        note = state["comment"]
        self.choose(note, "api", "approve", ADMIN, 3)
        original = self.api.request

        def unavailable(path, *args, **kwargs):
            if path.startswith("collaborators/owner/"):
                raise TemporaryError("Unavailable", 503)
            return original(path, *args, **kwargs)

        with patch.object(self.api, "request", side_effect=unavailable):
            with self.assertRaises(TemporaryError):
                self.choose(note, "dependencies", "approve", MAINTAINER, 4)
        self.assertNotEqual(self.api.statuses[-1]["state"], "success")
        self.assertIn("api", self.api.files[self.api.artifacts[2]["id"]]["state.json"]["decisions"])

    def test_deleted_state_never_falls_back_to_an_older_approval(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "approve", ADMIN, 3)
        self.publish([{"name": name, "result": "pass", "diff": []} for name in REGISTRY], 4)
        self.api.artifacts.pop()
        self.assertEqual(self.publish(rows, 6)["decisions"], {})

    def test_missing_original_click_reopens_just_that_row(self):
        rows = [result(name) for name in REGISTRY]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "approve", ADMIN, 3)
        self.choose(note, "dependencies", "approve", ADMIN, 4)
        self.api.run_errors[3] = NotFound("Deleted", 404)
        self.assertEqual(set(self.publish(rows, 5)["decisions"]), {"dependencies"})

    def test_deleted_previous_collector_cannot_keep_old_green(self):
        self.publish([{"name": n, "result": "pass", "diff": []} for n in REGISTRY])
        self.api.run_errors[1] = NotFound("Deleted", 404)
        self.api.start_run(3, "collect", "pull_request", WRITER)
        self.api.records[3]["conclusion"] = "failure"
        self.api.start_run(4, "review", "workflow_run", BOT)
        with self.assertRaises(ValueError):
            publish(self.api, {"workflow_run": {"id": 3}}, locked_pr=1)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")

    def test_duplicate_publication_preserves_rejection_and_late_completion_is_ignored(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "reject", ADMIN, 3)
        self.api.start_run(4, "review", "workflow_run", BOT)
        self.assertIsNone(publish(self.api, {"workflow_run": {"id": 1}}, locked_pr=1))
        self.assertEqual(len(self.api.notes), 1)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.publish(rows, 5)
        count = len(self.api.statuses)
        self.assertIsNone(publish(self.api, {"workflow_run": {"id": 1}}, locked_pr=1))
        self.assertEqual(len(self.api.statuses), count)

    def rapid(self, reverse=False, shared_actor=False):
        note = self.publish([result(n) for n in REGISTRY])["comment"]
        events = []
        with patch.object(self, "save_and_apply", side_effect=lambda _, ev: events.append(ev)):
            self.choose(note, "api", "approve", ADMIN, 3)
            self.choose(note, "dependencies", "approve", ADMIN if shared_actor else MAINTAINER, 4)
        for i in [1, 0] if reverse else [0, 1]:
            os.environ["GITHUB_RUN_ID"] = str(3 + i)
            state = self.save_and_apply(edit, events[i])
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        self.assertEqual(state["decisions"]["api"]["id"], ADMIN["id"])
        self.assertEqual(state["decisions"]["dependencies"]["id"], events[1]["sender"]["id"])
        self.assertEqual(self.api.notes[note]["body"], render(state))
        count = len(self.api.statuses)
        self.assertIsNone(edit(self.api, events[0]))
        self.assertEqual(len(self.api.statuses), count)

    def test_two_quick_clicks(self):
        self.rapid(shared_actor=True)

    def test_two_people_click(self):
        self.rapid()

    def test_reverse_delivery(self):
        self.rapid(reverse=True)

    def test_bot_does_not_overwrite_a_click_during_apply(self):
        note = self.publish([result(n) for n in REGISTRY])["comment"]
        events = []
        with patch.object(self, "save_and_apply", side_effect=lambda _, ev: events.append(ev)):
            self.choose(note, "api", "approve", ADMIN, 3)
            state = edit(self.api, events[0])
            self.api.save(3, STATE_ARTIFACT, {"state.json": state})
            self.choose(note, "dependencies", "reject", MAINTAINER, 4)
        os.environ["GITHUB_RUN_ID"] = "3"
        apply(self.api, state, events[0])
        self.assertIn("[x] Reject", self.api.notes[note]["body"])
        os.environ["GITHUB_RUN_ID"] = "4"
        self.save_and_apply(edit, events[1])
        self.assertEqual(self.api.statuses[-1]["state"], "failure")

    def test_approve_all_is_one_edit_and_only_changed_row_reopens(self):
        for count in (4, 10):
            self.api = GitHubRecords()
            with (
                self.subTest(count=count),
                patch.dict(
                    REGISTRY, {f"check{i}": f"guards/check{i}" for i in range(count)}, clear=True
                ),
            ):
                rows = [result(n) for n in REGISTRY]
                note = self.publish(rows, count * 10)["comment"]
                self.assertIsNone(self.bulk(note, count * 10 + 2, WRITER))
                approved = self.bulk(note, count * 10 + 3)
                self.assertEqual(self.api.statuses[-1]["state"], "success")
                self.assertEqual(len(approved["decisions"]), count)
                self.assertEqual(
                    {r["run"] for r in approved["decisions"].values()}, {count * 10 + 3}
                )
                self.assertEqual(
                    len({r["fingerprint"] for r in approved["decisions"].values()}), count
                )
                self.assertNotIn("Approve all", self.api.notes[note]["body"])
                rows[0]["diff"][0]["after"] = "newer"
                fresh = self.publish(rows, count * 10 + 4)
                self.assertEqual(set(fresh["decisions"]), set(REGISTRY) - {"check0"})

    def test_bulk_preserves_prior_decision_and_author(self):
        for i, choice in enumerate(["approve", "reject"]):
            self.api = GitHubRecords()
            rows = [result(n) for n in REGISTRY]
            rows[0]["diff"][0]["after"] = str(i)
            note = self.publish(rows, 10 * i + 1)["comment"]
            self.choose(note, "dependencies", choice, MAINTAINER, 10 * i + 3)
            state = self.bulk(note, 10 * i + 4)
            self.assertEqual(state["decisions"]["dependencies"]["id"], MAINTAINER["id"])
            self.assertEqual(
                self.api.statuses[-1]["state"], "success" if choice == "approve" else "failure"
            )

    def test_context_change_inside_unchanged_wrapper_reopens_only_its_row(self):
        with patch.dict(REGISTRY, {"api": "guardrails/api/run"}):
            rows = [result(n) for n in REGISTRY]
            self.api.trees["guardrails/api"] = "tree-a"
            note = self.publish(rows)["comment"]
            self.bulk(note, 3)
            self.api.pr["base"]["sha"] = "policy-after-helper-change"
            self.api.pr["merge_commit_sha"] = "merge-after-helper-change"
            self.api.trees["guardrails/api"] = "tree-b"
            self.assertEqual(set(self.publish(rows, 4)["decisions"]), {"dependencies"})
            self.api.runtimes["dependencies"] = "python-3.15"
            self.assertEqual(self.publish(rows, 6)["decisions"], {})

    def test_cosmetic_review_workflow_edit_keeps_matching_receipts(self):
        rows = [result(n) for n in REGISTRY]
        self.bulk(self.publish(rows)["comment"], 3)
        self.api.pr["base"]["sha"] = "policy-after-docs"
        self.api.pr["merge_commit_sha"] = "merge-after-docs"
        self.api.trees[".github/workflows/review.yml"] = "comment-only"
        self.assertEqual(set(self.publish(rows, 4)["decisions"]), set(REGISTRY))

    def test_clean_report_ignores_outage_but_still_breaks_approval_chain(self):
        rows = [result(name) for name in REGISTRY]
        approved = self.publish(rows)
        self.bulk(approved["comment"], 3)
        self.api.pr["head"]["sha"] = "next"
        self.api.pr["merge_commit_sha"] = "merged-next"
        with patch.dict(self.api.run_errors, {3: TemporaryError("Unavailable", 503)}):
            clean = self.publish([dict(name=n, result="pass", diff=[]) for n in REGISTRY], 4)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        self.assertEqual(clean["comment"], 0)
        # The clean snapshot still breaks the chain if the same finding returns.
        self.assertEqual(self.publish(rows, 6)["decisions"], {})

    def test_preview_is_independent_of_old_approval_outage(self):
        rows = [result(name) for name in REGISTRY]
        self.bulk(self.publish(rows)["comment"], 3)
        self.api.policy = "b"
        self.api.pr["base"].update(ref="feature", sha="feature-base")
        self.api.pr["merge_commit_sha"] = "stack"
        with patch.dict(self.api.run_errors, {3: TemporaryError("Unavailable", 503)}):
            preview = self.publish(rows, 4)
        self.assertIn("Preview only", self.api.notes[preview["comment"]]["body"])
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_only_candidate_caller_requires_a_separate_file_read(self):
        with patch.object(self.api, "file", wraps=self.api.file) as read:
            self.publish([result(n) for n in REGISTRY])
        self.assertEqual(
            [c.args[1] for c in read.call_args_list if c.args[0] == review.COLLECT], ["m"]
        )

    def test_incomplete_policy_tree_never_uses_unverified_caller(self):
        request = self.api.request

        def incomplete(path, *args, **kwargs):
            if path.startswith("git/trees/"):
                return {"truncated": True, "tree": []}
            return request(path, *args, **kwargs)

        with patch.object(self.api, "request", side_effect=incomplete):
            with self.assertRaisesRegex(ValueError, "Incomplete policy tree"):
                self.publish([result(name) for name in REGISTRY])
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.assertFalse(self.api.notes)

    def test_stack_uses_trusted_policy_and_retargets_after_merge_or_close(self):
        self.api.policy = "policy-on-main"
        self.api.pr["base"].update(sha="parent", ref="feature-a")
        rows = [result(n) for n in REGISTRY]
        original = self.api.file

        def policy_files(path, ref):
            if path.endswith(".json"):
                self.assertEqual(ref, "policy-on-main")
            return original(path, ref)

        with patch.object(self.api, "file", side_effect=policy_files):
            state = self.publish(rows)
        body = self.api.notes[state["comment"]]["body"]
        self.assertIn("Preview", body)
        self.assertNotIn("- [ ]", body)
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.api.pr["base"].update(sha="policy-on-main", ref="main")
        self.api.pr["merge_commit_sha"] = "after-close"
        self.assertFalse(self.publish(rows, 3)["decisions"])
        self.api.policy = "main-after-merge"
        self.api.pr["base"]["sha"] = self.api.policy
        self.api.pr["merge_commit_sha"] = "after-merge"
        self.publish([{"name": n, "result": "pass", "diff": []} for n in REGISTRY], 5)
        self.assertEqual(self.api.statuses[-1]["state"], "success")

    def test_trusted_release_is_a_distinct_target(self):
        rows = [result(n) for n in REGISTRY]
        self.bulk(self.publish(rows)["comment"], 3)
        self.api.policy = "b"
        self.api.pr["base"].update(sha="release", ref="release/9.1")
        with patch.dict(os.environ, {"TRUSTED_TARGETS": "release/9.1"}):
            state = self.publish(rows, 4)
            self.assertEqual(state["decisions"], {})
            self.assertNotIn("Preview", self.api.notes[state["comment"]]["body"])
            self.bulk(state["comment"], 6)
            self.assertEqual(self.api.statuses[-1]["state"], "success")
            self.api.pr["base"]["sha"] = "new-release"
            review.invalidate(self.api, 1)
            self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_upgrade_requires_exact_preapproved_caller_blob(self):
        original = self.api.file
        new_blob = "c" * 40

        def upgraded(path, ref):
            if ref == "m" and path == ".github/workflows/collect.yml":
                return {"sha": new_blob}
            return original(path, ref)

        rows = [result(n) for n in REGISTRY]
        with patch.object(self.api, "file", side_effect=upgraded):
            with self.assertRaises(ValueError):
                self.publish(rows)
            with patch.dict(os.environ, {"APPROVED_COLLECTOR_BLOB": new_blob}):
                state = self.publish(rows, 3)
            self.assertTrue(state["comment"])

    def test_newer_in_progress_collection_blocks_a_late_approval(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        self.api.start_run(3, "collect", "pull_request", WRITER)
        self.api.records[3].update(status="in_progress", conclusion=None)
        self.choose(note, "api", "approve", ADMIN, 4)
        self.assertNotEqual(self.api.statuses[-1]["state"], "success")

    def test_target_advancing_during_status_write_is_detected(self):
        publish_status = self.api.status

        def move_target(state, verdict, message):
            if verdict == "success":
                self.api.live_base = "advanced"
            publish_status(state, verdict, message)

        with patch.object(self.api, "status", side_effect=move_target):
            self.publish([{"name": n, "result": "pass", "diff": []} for n in REGISTRY])
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_missing_active_snapshot_gives_recovery_instructions(self):
        state = self.publish([result(n) for n in REGISTRY])
        self.api.artifacts[-1]["expired"] = True
        self.choose(state["comment"], "api", "approve", ADMIN, 3)
        self.assertIn("refresh", self.api.statuses[-1]["description"])
        self.assertNotEqual(self.api.statuses[-1]["state"], "success")

    def test_deleted_report_is_not_approvable(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        self.api.artifacts[0]["expired"] = True
        self.choose(note, "api", "approve", ADMIN, 3)
        self.assertNotEqual(self.api.statuses[-1]["state"], "success")

    def test_one_rejection_waits_for_all_checks_and_keeps_per_editor_receipts(self):
        state = self.publish([result("dependencies"), result("api")])
        note = state["comment"]
        self.assertEqual(self.api.notes[note]["body"].splitlines()[0], "## DiffLens")
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.assertEqual(self.api.notes[note]["body"].count("<details>"), 2)
        state = self.choose(note, "api", "reject", ADMIN, 3)
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.assertEqual(state["decisions"]["api"]["id"], ADMIN["id"])
        state = self.choose(note, "dependencies", "approve", MAINTAINER, 4)
        self.assertEqual(state["decisions"]["dependencies"]["id"], MAINTAINER["id"])
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.assertEqual(self.api.statuses[-1]["description"], "A guardrail was rejected")

    def test_second_approval_preserves_first_when_newer_artifact_has_lower_id(self):
        note = self.publish([result("api"), result("dependencies")])["comment"]
        self.choose(note, "dependencies", "approve", ADMIN, 3)
        # Artifact IDs are opaque. A later upload can have a lower ID.
        first, second = [a for a in self.api.artifacts if a["name"] == STATE_ARTIFACT]
        for artifact, new_id in ((first, 9002), (second, 9001)):
            self.api.files[new_id] = self.api.files.pop(artifact["id"])
            artifact["id"] = new_id
        state = self.choose(note, "api", "approve", MAINTAINER, 4)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        self.assertEqual(state["decisions"]["dependencies"]["run"], 3)
        self.assertEqual(state["decisions"]["api"]["run"], 4)

    def test_equal_upload_times_use_explicit_status_pointer(self):
        rows = [result("api"), result("dependencies")]
        note = self.publish(rows)["comment"]
        self.choose(note, "dependencies", "approve", ADMIN, 3)
        first, second = [a for a in self.api.artifacts if a["name"] == STATE_ARTIFACT]
        second["created_at"] = first["created_at"]
        self.choose(note, "api", "approve", MAINTAINER, 4)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        fresh = self.publish(rows, run=5)
        self.assertEqual(set(fresh["decisions"]), set(REGISTRY))
        self.assertNotEqual(fresh["comment"], note)

    def test_wrong_role_is_restored_and_old_comment_cannot_approve_new_candidate(self):
        rows = [result("api"), result("dependencies")]
        state = self.publish(rows)
        note = state["comment"]
        pointer = self.api.statuses[-1]["target_url"]
        self.assertIsNone(self.choose(note, "api", "approve", WRITER, 3))
        self.assertEqual(self.api.statuses[-1]["target_url"], pointer)
        self.assertEqual(self.api.notes[note]["body"], render(state))
        self.api.pr["head"]["sha"] = "new-head"
        self.api.pr["merge_commit_sha"] = "new-merge"
        newer = self.publish(rows, run=4)
        self.assertNotEqual(note, newer["comment"])
        self.assertIsNone(self.choose(note, "api", "approve", MAINTAINER, 6))
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_missing_registered_result_blocks_collection(self):
        with self.assertRaises(ValueError):
            self.publish([result("api")])
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.assertFalse(self.api.notes)

    def test_rebase_reuses_valid_receipts_and_reopens_only_changed_findings(self):
        rows = [result("api"), result("dependencies")]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "approve", ADMIN, 3)
        self.choose(note, "dependencies", "approve", MAINTAINER, 4)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        self.api.pr["base"]["sha"] = "base2"
        self.api.pr["head"]["sha"] = "head2"
        self.api.pr["merge_commit_sha"] = "merge2"
        state = self.publish(rows, run=5)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        self.assertEqual(state["decisions"]["dependencies"]["run"], 4)
        self.api.pr["head"]["sha"] = "head3"
        self.api.pr["merge_commit_sha"] = "merge3"
        rows[1]["diff"][0]["after"] = "different"
        state = self.publish(rows, run=7)
        self.assertEqual(set(state["decisions"]), {"api"})
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.api.records[3]["actor"] = WRITER  # GitHub cannot corroborate the saved actor.
        state = self.publish(rows, run=9)
        self.assertEqual(state["decisions"], {})

    def test_receipts_from_before_a_failed_collection_cannot_override_that_failure(self):
        rows = [result("api"), {**result("dependencies"), "result": "pass", "diff": []}]
        note = self.publish(rows)["comment"]
        with self.assertRaises(ValueError):
            self.publish(rows[:1], run=3)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.choose(note, "api", "approve", ADMIN, 5)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")

    def test_clean_collection_marks_exact_head_success_without_creating_comment(self):
        self.api.pr["base"]["sha"] = "b" * 40
        self.publish([{"name": name, "result": "pass", "diff": []} for name in REGISTRY])
        status = self.api.statuses[-1]
        self.assertEqual(status["context"], "DiffLens")
        self.assertEqual(
            status["description"], f"DiffLens passed on base {'b' * 40} with policy {'b' * 40}"
        )
        self.assertEqual(status["target_url"], self.api.run_url(2) + "#difflens-1-1-1-1-state")
        self.assertEqual((status["state"], status["sha"]), ("success", self.api.pr["head"]["sha"]))
        self.assertEqual(self.api.notes, {})

    def test_cached_pr_and_merge_parents_do_not_prove_target_tip(self):
        self.api.live_base = "advanced"
        with self.assertRaisesRegex(ValueError, "Target branch advanced"):
            self.publish([{"name": name, "result": "pass", "diff": []} for name in REGISTRY])
        self.assertEqual(self.api.statuses[-1]["state"], "failure")

    def test_target_advancing_during_review_prevents_a_green_status(self):
        rows = [result("api"), {"name": "dependencies", "result": "pass", "diff": []}]
        state = self.publish(rows)
        # The cached PR object and its synthetic merge still agree with the old target.
        self.api.live_base = "advanced"
        with self.assertRaisesRegex(ValueError, "Target branch advanced"):
            self.choose(state["comment"], "api", "approve", ADMIN, 3)
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_target_moves_between_preparing_and_writing_final_status(self):
        rows = [{"name": name, "result": "pass", "diff": []} for name in REGISTRY]
        state = self.publish(rows)
        self.api.status(
            {**state, "target_url": state["expected_url"]},
            "pending",
            "Validating the current collection",
        )
        with patch("review.target_tip", side_effect=["b", "advanced"]):
            with self.assertRaisesRegex(ValueError, "Target branch advanced"):
                apply(self.api, state, {})
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_target_push_invalidates_an_existing_green_until_fresh_collection(self):
        rows = [{"name": name, "result": "pass", "diff": []} for name in REGISTRY]
        self.publish(rows)
        collector_link = self.api.statuses[-1]["target_url"]
        self.api.live_base = "advanced"
        review.invalidate(self.api, 1)
        self.assertEqual(self.api.statuses[-1]["state"], "pending")
        self.assertEqual(self.api.statuses[-1]["target_url"], collector_link)
        count = len(self.api.statuses)
        review.invalidate(self.api, 1)
        self.assertEqual(len(self.api.statuses), count)

        self.api.pr["base"]["sha"] = self.api.live_base
        self.api.pr["merge_commit_sha"] = "fresh-merge"
        self.publish(rows, run=3)
        self.assertEqual(self.api.statuses[-1]["state"], "success")
        # A delayed push handler must preserve this newer, correctly based green.
        count = len(self.api.statuses)
        review.invalidate(self.api, 1)
        self.assertEqual(len(self.api.statuses), count)

    def test_new_pr_to_different_target_from_same_branch_has_its_own_lock(self):
        api = self.api
        self.publish([dict(name=n, result="pass", diff=[]) for n in REGISTRY])
        api.start_run(3, "collect", "pull_request", WRITER)
        api.records[3]["pull_requests"] = [{"number": 2}]
        api.start_run(4, "review", "workflow_run", BOT)
        other = deepcopy(api.pr)
        other["number"] = 2
        other["base"]["ref"] = "release/9.0"
        original = api.request

        def both(url, *args):
            return [api.pr, other] if url.startswith("pulls?") else original(url, *args)

        with patch.object(api, "request", both):
            publish(api, {"workflow_run": api.records[3]}, locked_pr=2)
        self.assertEqual(api.statuses[-1]["state"], "failure")

    def test_retarget_at_write_invalidates_same_head_even_on_untrusted_target(self):
        api = self.api
        post = api.status

        def retarget(state, verdict, message):
            post(state, verdict, message)
            if verdict == "success":
                api.pr["base"]["ref"] = "feature-A"

        with patch.object(api, "status", retarget):
            self.publish([dict(name=n, result="pass", diff=[]) for n in REGISTRY])
        self.assertEqual(api.statuses[-1]["state"], "pending")

    def test_deleted_new_run_metadata_cannot_preserve_previous_green(self):
        api = self.api
        self.publish([dict(name=n, result="pass", diff=[]) for n in REGISTRY])
        api.start_run(3, "collect", "pull_request", WRITER)
        api.records[3]["conclusion"] = "failure"
        api.start_run(4, "review", "workflow_run", BOT)
        with patch.object(api, "run", side_effect=review.NotFound("missing")):
            with self.assertRaises(review.NotFound):
                publish(api, {"workflow_run": api.records[3]}, locked_pr=1)
        self.assertEqual(api.statuses[-1]["state"], "failure")

    def test_retry_after_role_outage_rechecks_the_exact_prior_writer(self):
        rows = [result(name) for name in REGISTRY]
        self.bulk(self.publish(rows)["comment"], 3)
        self.api.pr["head"]["sha"] = "rebased"
        self.api.pr["merge_commit_sha"] = "rebased-merge"
        with patch("review.human_allowed", side_effect=TemporaryError("Unavailable", 503)):
            with self.assertRaises(TemporaryError):
                self.publish(rows, 4)
        self.assertNotEqual(self.api.statuses[-1]["state"], "success")
        self.publish(rows, 6)
        self.assertEqual(self.api.statuses[-1]["state"], "success")

    def test_conflicting_edit_to_the_same_row_between_prepare_and_apply_is_ambiguous(self):
        note = self.publish([result(n) for n in REGISTRY])["comment"]
        events = []
        with patch.object(self, "save_and_apply", side_effect=lambda _, ev: events.append(ev)):
            self.choose(note, "api", "approve", ADMIN, 3)
            state = edit(self.api, events[0])
            self.api.save(3, STATE_ARTIFACT, {"state.json": state})
            self.choose(note, "api", "reject", MAINTAINER, 4)
        os.environ["GITHUB_RUN_ID"] = "3"
        apply(self.api, state, events[0])
        self.assertEqual(self.api.statuses[-1]["target_url"], state["expected_url"])
        os.environ["GITHUB_RUN_ID"] = "4"
        self.save_and_apply(edit, events[1])
        self.assertIn("- [ ] Approve `api`", self.api.notes[note]["body"])
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_an_expired_individual_decision_preserves_the_other_valid_row(self):
        rows = [result(n) for n in REGISTRY]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "approve", ADMIN, 3)
        self.choose(note, "dependencies", "approve", MAINTAINER, 4)
        next(a for a in self.api.artifacts if a["workflow_run"]["id"] == 3)["expired"] = True
        self.api.pr["head"]["sha"] = "new"
        self.assertEqual(set(self.publish(rows, 5)["decisions"]), {"dependencies"})
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_new_commit_reopens_rejected_row_after_bulk_decision(self):
        rows = [result(n) for n in REGISTRY]
        note = self.publish(rows)["comment"]
        self.choose(note, "api", "reject", ADMIN, 3)
        self.bulk(note, 4)
        self.assertEqual(self.api.statuses[-1]["state"], "failure")
        self.api.pr["head"]["sha"] = "new"
        self.assertEqual(set(self.publish(rows, 5)["decisions"]), {"dependencies"})
        self.assertEqual(self.api.statuses[-1]["state"], "pending")

    def test_failed_newer_run_wins_if_the_old_collection_finishes_last(self):
        self.api.start_run(1, "collect", "pull_request", WRITER)
        self.api.start_run(2, "collect", "pull_request", WRITER)
        self.api.records[2]["conclusion"] = "cancelled"
        self.api.start_run(3, "review", "workflow_run", BOT)
        with self.assertRaises(ValueError):
            publish(self.api, {"workflow_run": {"id": 2}}, locked_pr=1)
        latest = self.api.statuses[-1]
        self.api.start_run(4, "review", "workflow_run", BOT)
        self.assertIsNone(publish(self.api, {"workflow_run": {"id": 1}}, locked_pr=1))
        self.assertEqual(self.api.statuses[-1], latest)
        self.assertEqual(latest["state"], "failure")
