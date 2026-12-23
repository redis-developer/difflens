import unittest
from unittest.mock import Mock

from review import publish
from routing import affected_prs


class ReviewRoutingTests(unittest.TestCase):
    def test_routing_ignores_direct_comment_edits(self):
        self.assertEqual(affected_prs(Mock(), "issue_comment", {"issue": {"number": 12}}), [])

    def test_fork_publication_rechecks_ownership_after_waiting_for_a_lock(self):
        api = Mock(repo="org/project")
        fork = {"id": 42, "owner": {"login": "contributor"}}
        api.run.return_value = {
            "path": ".github/workflows/collect.yml",
            "event": "pull_request",
            "repository": {"full_name": api.repo},
            "head_repository": fork,
            "head_branch": "feature",
            "run_attempt": 1,
            "head_sha": "abc",
            "pull_requests": [],
        }
        api.request.return_value = [
            {"number": 5, "head": {"repo": fork, "sha": "old"}},
            {"number": 12, "head": {"repo": fork, "sha": "abc"}},
        ]
        self.assertEqual(affected_prs(api, "workflow_run", {"workflow_run": {"id": 8}}), [12])
        # The original PR closed while queued. A different PR now owns the same head.
        api.request.return_value = [{"number": 15, "head": {"repo": fork, "sha": "abc"}}]
        self.assertIsNone(publish(api, {"workflow_run": {"id": 8}}, locked_pr=12))
        api.status.assert_not_called()

    def test_default_branch_push_routes_all_open_target_prs_including_later_pages(self):
        api = Mock(default_branch="main")
        api.request.side_effect = [
            [{"number": number} for number in range(1, 101)],
            [{"number": 114}],
        ]
        self.assertEqual(affected_prs(api, "push", {"ref": "refs/heads/feature"}), [])
        self.assertEqual(
            affected_prs(api, "push", {"ref": "refs/heads/main"}), [*range(1, 101), 114]
        )
        self.assertIn("base=main", api.request.call_args.args[0])
        self.assertIn("page=2", api.request.call_args.args[0])

    def test_publisher_can_lock_an_associated_pr_before_live_validation(self):
        api = Mock()
        event = {"workflow_run": {"id": 10, "pull_requests": [{"number": 12}]}}
        self.assertEqual(affected_prs(api, "workflow_run", event), [12])
        api.run.assert_not_called()
