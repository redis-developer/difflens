import unittest

from review import authorized, review_candidate


class CandidateTests(unittest.TestCase):
    def test_merge_belongs_to_current_base_and_head(self):
        pr = {
            "state": "open",
            "base": {"sha": "B", "ref": "main"},
            "head": {"sha": "H"},
            "merge_commit_sha": "M",
        }
        state = {"base": "B", "head": "H", "merge": "M", "base_ref": "main"}
        self.assertTrue(review_candidate(pr, state, ["B", "H"]))
        self.assertFalse(review_candidate(pr, state, ["X", "H"]))
        self.assertFalse(review_candidate({**pr, "merge_commit_sha": "NEW"}, state, ["B", "H"]))

    def test_exact_human_id_and_repository_role(self):
        actor = {"id": 12, "login": "reviewer", "type": "User"}
        body = {"user": actor, "role_name": "maintain"}
        self.assertTrue(authorized(actor, body))
        self.assertFalse(authorized(actor, {**body, "role_name": "write"}))
        self.assertFalse(authorized(actor, {**body, "user": {**actor, "id": 13}}))

    def test_only_exact_human_roles_can_approve(self):
        actor = {"type": "User", "login": "human", "id": 8}
        for role in ("admin", "maintain", "write", "triage", "read", "custom", "none"):
            with self.subTest(role=role):
                permission = {"user": actor, "role_name": role}
                self.assertEqual(authorized(actor, permission), role in ("admin", "maintain"))
                self.assertFalse(authorized({**actor, "type": "Bot"}, permission))
