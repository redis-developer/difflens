"""Exercise the gh boundary with captured-style HTTP envelopes and real ZIPs."""

import hashlib
import io
import json
import subprocess
import unittest
import zipfile
from unittest.mock import patch

import github_api


def response(status=200, body=b'{"ok":true}', headers=b""):
    """Model gh api --include output. Error details must not reach Actions logs."""
    wire = f"HTTP/2.0 {status} Status\r\n".encode() + headers + b"\r\n" + body
    return subprocess.CompletedProcess([], int(status >= 400), wire, b"sensitive details")


def bundle(**values):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in values.items():
            archive.writestr(name, value)
    payload = data.getvalue()
    return {
        "id": 99,
        "expired": False,
        "size_in_bytes": len(payload),
        "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
    }, response(body=payload)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.api = github_api.GitHub("example/project")
        self.run_gh = self.enterContext(patch("github_api.subprocess.run"))
        self.sleep = self.enterContext(patch("time.sleep"))

    def test_transient_reads_retry_without_losing_authority(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                self.run_gh.reset_mock()
                self.run_gh.side_effect = [response(status), response()]
                self.assertEqual(self.api.request("collaborators/a/permission"), {"ok": True})
                self.assertEqual(self.run_gh.call_count, 2)
                self.assertIn("--include", self.run_gh.call_args.args[0])

    def test_missing_resources_workflow_permissions_and_limits_are_distinct(self):
        for status, exc, headers in (
            (404, "NotFound", b""),
            (410, "NotFound", b""),
            (403, "GitHubError", b""),
            (403, "TemporaryError", b"X-Ratelimit-Remaining: 0\r\n"),
            (429, "TemporaryError", b"Retry-After: 120\r\n"),
        ):
            with self.subTest(status=status, exc=exc):
                self.run_gh.reset_mock()
                self.run_gh.return_value = response(status, headers=headers)
                with self.assertRaises(RuntimeError) as caught:
                    self.api.run(42)
                self.assertEqual(type(caught.exception).__name__, exc)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn("sensitive", str(caught.exception))
                self.run_gh.assert_called_once()

    def test_short_rate_limit_delay_is_respected(self):
        self.run_gh.side_effect = [response(429, headers=b"Retry-After: 4\r\n"), response()]
        self.assertEqual(self.api.run(42), {"ok": True})
        self.sleep.assert_called_once_with(4)

    def test_timeout_and_persistent_server_error_are_bounded(self):
        for error in (subprocess.TimeoutExpired("gh", 60), response(503)):
            with self.subTest(error=type(error)):
                self.run_gh.reset_mock()
                self.run_gh.side_effect = [error] * 4
                with self.assertRaises(github_api.TemporaryError):
                    self.api.run(42)
                self.assertEqual(self.run_gh.call_count, 3)

    def test_uncertain_writes_are_not_replayed(self):
        for method in ("POST", "PATCH"):
            self.run_gh.reset_mock()
            self.run_gh.return_value = response(503)
            with self.assertRaises(github_api.TemporaryError):
                self.api.request("issues/1/comments", {"body": "comment"}, method)
            self.run_gh.assert_called_once()

    def test_archive_downloaded_once_and_both_members_checked(self):
        art, self.run_gh.return_value = bundle(candidate=b'{"pr":1}', report=b'{"checks":[]}')
        self.assertEqual(self.api.artifact(art, "candidate"), {"pr": 1})
        self.assertEqual(self.api.artifact(art, "report"), {"checks": []})
        for invalid in (dict(art, digest="wrong"), dict(art, expired=True)):
            with self.assertRaises(ValueError):
                self.api.artifact(invalid, "report")
        self.run_gh.assert_called_once()

    def test_downloaded_json_is_unambiguous(self):
        art, self.run_gh.return_value = bundle(duplicate=b'{"pr":1,"pr":2}', nan=b'{"v":NaN}')
        for member in ("duplicate", "nan"):
            with self.assertRaises(ValueError):
                self.api.artifact(art, member)

    def test_immutable_file_reads_are_cached_but_branch_reads_stay_live(self):
        self.run_gh.return_value = response()
        for ref in ("main", "main", "f" * 40, "f" * 40):
            self.api.file(".github/guardrails.json", ref)
        self.assertEqual(self.run_gh.call_count, 3)

    def test_merge_parents_are_cached_only_for_a_full_sha_in_one_step(self):
        sha = "a" * 40
        self.run_gh.return_value = response(body=b'{"parents":[{"sha":"B"},{"sha":"H"}]}')
        for ref in (sha, sha, "main", "main", sha[:7], sha[:7]):
            self.assertEqual(self.api.parents(ref), ["B", "H"])
        self.assertEqual(self.run_gh.call_count, 5)
        github_api.GitHub(self.api.repo).parents(sha)
        self.assertEqual(self.run_gh.call_count, 6)

    def test_invalid_archive_never_enters_the_cache(self):
        art, good = bundle(report=b'{"ok":true}')
        self.run_gh.side_effect = [response(body=b"truncated"), good]
        with self.assertRaises(ValueError):
            self.api.artifact(art, "report")
        self.assertEqual(self.api.artifact(art, "report"), {"ok": True})

    def test_status_links_to_active_state_and_follows_pagination(self):
        state = {"head": "abc", "run": 5, "target_url": self.api.run_url(6)}
        self.run_gh.return_value = response()
        self.api.status(state, "pending", "Waiting")
        posted = json.loads(self.run_gh.call_args.kwargs["input"])
        self.assertEqual(posted["context"], "DiffLens")
        self.assertEqual(posted["target_url"], self.api.run_url(6))
        self.run_gh.side_effect = [
            response(body=json.dumps([{"context": "another"}] * 100).encode()),
            response(body=json.dumps([posted]).encode()),
        ]
        self.assertEqual(self.api.gate_status("abc"), posted)

    def test_connection_failure_is_not_a_denial(self):
        offline = subprocess.CompletedProcess([], 1, b"", b"network timeout")
        self.run_gh.side_effect = [offline, response()]
        self.assertEqual(self.api.run(42), {"ok": True})

    def test_missing_member_in_an_otherwise_valid_archive_is_invalid(self):
        art, self.run_gh.return_value = bundle(other=b"{}")
        with self.assertRaises(ValueError):
            self.api.artifact(art, "report.json")
