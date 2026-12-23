import unittest
from copy import deepcopy

import decisions


def sample_state():
    row = {
        "name": "dependencies",
        "result": "needs_review",
        "diff": [
            {
                "entity": "dependency",
                "identity": "click",
                "action": "modify",
                "before": "8.3.3",
                "after": "8.3.4",
            }
        ],
    }
    return {
        "repo": "example/project",
        "pr": 1,
        "head": "a" * 40,
        "base": "b" * 40,
        "merge": "c" * 40,
        "run": 100,
        "report": {"checks": [row]},
        "decisions": {},
        "fingerprints": {"dependencies": "d" * 64},
    }


class ReviewTests(unittest.TestCase):
    def test_live_marks_distinguish_queued_choices_from_conflicting_or_removed_choices(self):
        state = sample_state()
        rows = state["report"]["checks"]
        rows.extend([{**rows[0], "name": "api"}, {"name": "clean", "result": "pass", "diff": []}])
        body = decisions.render(state)
        first = body.replace("- [ ] Approve `dependencies`", "- [x] Approve `dependencies`")
        queued = first.replace("- [ ] Reject `api`", "- [x] Reject `api`")
        conflict = first.replace("- [ ] Reject `dependencies`", "- [x] Reject `dependencies`")

        state["decisions"]["dependencies"] = {"choice": "approve", "login": "alice"}
        self.assertEqual(decisions.pending_names(state), ["api"])
        self.assertFalse(decisions.has_unverified_marks(state, first))
        self.assertTrue(decisions.has_unverified_marks(state, queued))
        self.assertTrue(decisions.still_selected(state, queued, "dependencies", "approve"))
        for altered in (conflict, body, first.replace("8.3.3", "3.0")):
            self.assertFalse(decisions.still_selected(state, altered, "dependencies", "approve"))

    def test_only_the_new_edit_counts_even_when_another_box_is_already_checked(self):
        state = sample_state()
        rows = state["report"]["checks"]
        rows.append({**rows[0], "name": "api"})
        body = decisions.render(state)
        first = body.replace("- [ ] Approve `dependencies`", "- [x] Approve `dependencies`")
        second = first.replace("- [ ] Reject `api`", "- [x] Reject `api`")

        # GitHub may deliver the second user's change before the first user's.
        self.assertEqual(decisions.parse_edit(state, first, second), ("api", "reject"))
        self.assertIsNone(decisions.parse_edit(state, body, second))
        state["decisions"]["api"] = {"choice": "reject", "login": "alice"}
        self.assertEqual(decisions.parse_edit(state, body, first), ("dependencies", "approve"))
        self.assertIsNone(decisions.parse_edit(state, first, second))

        # The first edit may also have been finalized before the second event runs.
        state["decisions"] = {"dependencies": {"choice": "approve", "login": "bob"}}
        self.assertEqual(decisions.parse_edit(state, first, second), ("api", "reject"))
        for left, right in [
            (first.replace("8.3.3", "8.0"), second.replace("8.3.3", "8.0")),
            (first, second.replace("8.3.3", "8.0")),
            (first, first.replace("- [ ] Reject `dependencies`", "- [x] Reject `dependencies`")),
        ]:
            self.assertIsNone(decisions.parse_edit(state, left, right))

    def test_conflicting_choices_on_the_same_row_never_count(self):
        state = sample_state()
        body = decisions.render(state)
        first = body.replace("- [ ] Approve `dependencies`", "- [x] Approve `dependencies`")
        second = first.replace("- [ ] Reject `dependencies`", "- [x] Reject `dependencies`")
        self.assertIsNone(decisions.parse_edit(state, first, second))
        self.assertIsNone(decisions.parse_edit(state, first, body))

    def test_render_has_collapsible_diff_then_visible_decisions(self):
        body = decisions.render(sample_state())
        self.assertIn("<details>", body)
        self.assertIn('- dependency "click": "8.3.3"', body)
        self.assertIn('+ dependency "click": "8.3.4"', body)
        self.assertIn("1 change", body)
        self.assertLess(body.index("</details>"), body.index("- [ ] Approve `dependencies`"))
        self.assertIn("- [ ] Approve `dependencies`", body)
        self.assertIn("- [ ] Reject", body)
        self.assertIn("https://github.com/example/project/actions/runs/100", body)

    def test_bulk_choice_requires_exact_pending_set_of_the_current_report(self):
        state = sample_state()
        checks = state["report"]["checks"]
        checks.extend(
            [{**checks[0], "name": "api"}, {"name": "clean", "result": "pass", "diff": []}]
        )
        body = decisions.render(state)
        bulk = "- [ ] ✅ Approve all remaining changes"
        self.assertIn(bulk, body)
        self.assertNotIn("clean", body)
        selection = body.replace(bulk, bulk.replace("[ ]", "[x]"))
        self.assertEqual(decisions.parse_edit(state, body, selection), ("*", "approve"))
        prior = body.replace("- [ ] Approve `api`", "- [x] Approve `api`")
        combined = selection.replace("- [ ] Approve `api`", "- [x] Approve `api`")
        self.assertIsNone(decisions.parse_edit(state, body, combined))
        self.assertIsNone(decisions.parse_edit(state, prior, combined))
        self.assertIsNone(decisions.parse_edit(state, selection, combined))
        self.assertIsNone(decisions.parse_edit(state, body, selection.replace("8.3.3", "0")))

        state["decisions"]["api"] = {"choice": "reject", "login": "alice"}
        self.assertIsNone(decisions.parse_edit(state, body, selection))
        latest = decisions.render(state)
        self.assertIn("**Rejected** by `alice`", latest)
        self.assertIn(bulk, latest)
        self.assertEqual(
            decisions.parse_edit(state, latest, latest.replace(bulk, bulk.replace("[ ]", "[x]"))),
            ("*", "approve"),
        )
        state["decisions"]["dependencies"] = {"choice": "approve", "login": "bob"}
        self.assertNotIn(bulk, decisions.render(state))

    def test_edit_accepts_only_one_checkbox_in_the_exact_active_report(self):
        state = sample_state()
        body = decisions.render(state)
        approve = body.replace("- [ ] Approve", "- [x] Approve")
        self.assertEqual(decisions.parse_edit(state, body, approve), ("dependencies", "approve"))
        altered = body.replace("## DiffLens", "## Other")
        self.assertIsNone(
            decisions.parse_edit(state, altered, altered.replace("- [ ] Approve", "- [x] Approve"))
        )
        self.assertEqual(
            decisions.parse_edit(state, body.replace("\n", "\r\n"), approve.replace("\n", "\r\n")),
            ("dependencies", "approve"),
        )
        for after in (
            body,
            approve.replace("- [ ] Reject", "- [x] Reject"),
            approve.replace("8.3.3", "8.0.0"),
            approve + "more",
        ):
            with self.subTest(after=after):
                self.assertIsNone(decisions.parse_edit(state, body, after))
        updated = deepcopy(state)
        updated["run"] = 101
        self.assertIsNone(decisions.parse_edit(updated, body, approve))

    def test_gate_waits_even_after_reject_until_other_row_decided(self):
        state = sample_state()
        api = deepcopy(state["report"]["checks"][0])
        api["name"] = "public-api"
        state["report"]["checks"].append(api)
        state["fingerprints"]["public-api"] = "e" * 64
        self.assertEqual(decisions.outcome(state), "pending")
        state["decisions"]["public-api"] = {
            "choice": "reject",
            "id": 1,
            "login": "owner",
            "fingerprint": "e" * 64,
            "run": 123,
        }
        self.assertEqual(decisions.outcome(state), "pending")
        state["decisions"]["dependencies"] = {
            "choice": "approve",
            "id": 2,
            "login": "maintainer",
            "fingerprint": "d" * 64,
            "run": 124,
        }
        self.assertEqual(decisions.outcome(state), "failure")
        state["decisions"]["public-api"]["choice"] = "approve"
        self.assertEqual(decisions.outcome(state), "success")
        self.assertIn("by `maintainer`", decisions.render(state))

    def test_clean_and_errored_checks_need_no_decision(self):
        state = sample_state()
        row = state["report"]["checks"][0]
        row.update(result="pass", diff=[])
        self.assertEqual(decisions.outcome(state), "success")
        row["result"] = "error"
        self.assertEqual(decisions.outcome(state), "failure")
        self.assertNotIn("- [ ]", decisions.render(state))

    def test_stacked_preview_shows_diff_but_never_takes_a_decision(self):
        state = sample_state()
        ordinary = decisions.render(state)
        state["preview"] = True
        body = decisions.render(state)
        self.assertIn("Preview", body)
        self.assertIn("retarget", body.lower())
        self.assertIn('dependency "click"', body)
        self.assertNotIn("- [ ]", body)
        self.assertIsNone(decisions.parse_edit(state, ordinary, ordinary.replace("[ ]", "[x]", 1)))

    def test_retry_message_is_part_of_the_verified_report(self):
        state = sample_state()
        state["notice"] = "An edit conflicted. Please select your choice again."
        body = decisions.render(state)
        self.assertIn(state["notice"], body)
        selected = body.replace("- [ ] Reject", "- [x] Reject")
        self.assertEqual(decisions.parse_edit(state, body, selected), ("dependencies", "reject"))
        self.assertIsNone(decisions.parse_edit(state, body, selected.replace(state["notice"], "")))

    def test_rebase_reuses_only_the_unchanged_approved_row_with_current_authority(self):
        previous = sample_state()
        api = deepcopy(previous["report"]["checks"][0])
        api["name"] = "public-api"
        previous["report"]["checks"].append(api)
        for row in previous["report"]["checks"]:
            name = row["name"]
            effect = decisions.fingerprint(previous["repo"], 1, "main", row, {"adapter": "v1"})
            previous["fingerprints"][name] = effect
            previous["decisions"][name] = {
                "choice": "approve",
                "login": "maintainer",
                "id": 7,
                "fingerprint": effect,
                "run": 50,
            }
        current = deepcopy(previous)
        current.update(head="f" * 40, base="1" * 40, merge="2" * 40, run=101, decisions={})

        def allowed(receipt):
            return receipt["id"] == 7

        self.assertEqual(
            decisions.reusable_decisions(previous, current, allowed), previous["decisions"]
        )
        changed = current["report"]["checks"][0]
        changed["diff"][0]["after"] = "8.5"
        current["fingerprints"][changed["name"]] = decisions.fingerprint(
            current["repo"], 1, "main", changed, {"adapter": "v1"}
        )
        self.assertEqual(
            set(decisions.reusable_decisions(previous, current, allowed)), {"public-api"}
        )
        self.assertEqual(decisions.reusable_decisions(previous, current, lambda r: False), {})
        previous["decisions"]["public-api"]["choice"] = "reject"
        self.assertEqual(decisions.reusable_decisions(previous, current, allowed), {})

    def test_long_diff_keeps_choices_and_discloses_truncation(self):
        state = sample_state()
        state["report"]["checks"][0]["diff"][0]["after"] = "x" * 90000
        body = decisions.render(state)
        self.assertLess(len(body.encode()), 65536)
        self.assertIn("Full diff in the report", body)
        self.assertLess(body.index("</details>"), body.index("Full diff in the report"))
        self.assertIn("0 of 1", body)
        self.assertIn("all changes", body)
        self.assertNotIn("x" * 200, body)
        self.assertIn("- [ ] Reject", body)

    def test_failed_check_disables_all_approval_controls(self):
        state = sample_state()
        good = decisions.render(state)
        state["report"]["checks"].append({"name": "api", "result": "error", "diff": []})
        self.assertNotIn("- [ ]", decisions.render(state))
        self.assertIsNone(decisions.parse_edit(state, good, good.replace("[ ]", "[x]", 1)))

    def test_reordering_findings_and_object_keys_preserves_only_the_same_effect(self):
        row = sample_state()["report"]["checks"][0]
        row["diff"].append({**row["diff"][0], "identity": "a", "after": {"min": "1", "max": "2"}})

        def digest(target="main", tool="v1"):
            return decisions.fingerprint("owner/project", 2, target, row, {"adapter": tool})

        original = digest()
        row["diff"].reverse()
        row["diff"][0]["after"] = {"max": "2", "min": "1"}
        self.assertEqual(original, digest())
        self.assertNotEqual(original, digest(target="release/9.1"))
        self.assertNotEqual(original, digest(tool="v2"))
        row["diff"][0]["before"] = "8"
        self.assertNotEqual(original, digest())

    def test_diff_data_cannot_introduce_extra_markdown_controls(self):
        state = sample_state()
        state["report"]["checks"][0]["diff"][0]["after"] = (
            "```\n</details>\n- [ ] Approve\n\u202e\r"
        )
        body = decisions.render(state)
        self.assertEqual(body.count("\n- [ ]"), 3)
        self.assertEqual(body.count("\n```\n"), 1)
        self.assertNotIn("\u202e", body)
