"""GitHub I/O for the trusted review job. All paths are relative to the consumer."""

import hashlib
import io
import json
import re
import subprocess
import time
import zipfile
from email.parser import BytesHeaderParser
from urllib.parse import quote, urlencode

from collector import MAX_REPORT_BYTES, parse_json

STATUS = "Redis Client Guardrails"
MAX_ARTIFACT_BYTES = 2 * MAX_REPORT_BYTES


class GitHubError(RuntimeError):
    """Expose status, never raw response bodies or CLI diagnostics."""

    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class NotFound(GitHubError):
    """The requested resource is missing or gone."""


class TemporaryError(GitHubError):
    """A failed request that does not invalidate an existing decision."""


def _response(result):
    """Classify gh errors using HTTP metadata. Preserve the original ZIP bytes."""
    parts = re.split(rb"\r?\n\r?\n", result.stdout, maxsplit=1)
    if len(parts) != 2 or not parts[0].startswith(b"HTTP/"):
        raise TemporaryError("GitHub CLI did not return an HTTP response")

    header, body = parts
    status = int(header.split()[1])
    if 200 <= status < 300:
        if result.returncode:
            raise TemporaryError("Incomplete GitHub response", status)
        return body

    message = f"GitHub API returned HTTP {status}"
    if status in (404, 410):
        raise NotFound(message, status)

    headers = BytesHeaderParser().parsebytes(header.partition(b"\n")[2])
    retry = headers.get("Retry-After", "")
    limited = status == 429 or (
        status == 403 and (retry or headers.get("X-RateLimit-Remaining") == "0")
    )
    if not limited and status not in (500, 502, 503, 504):
        raise GitHubError(message, status)
    # Without an explicit reset time, defer rate-limited reads to a later run.
    delay = int(retry) if retry.isdigit() else 60 if limited or retry else None
    raise TemporaryError(message, status, delay)


class GitHub:
    def __init__(self, repo):
        self.repo = repo
        self._immutable = {}

    def request(self, path, data=None, method="GET", raw=False):
        """Retry transient GETs only. Writes may already have taken effect."""
        endpoint = f"repos/{self.repo}/{path}".rstrip("/")
        command = ["gh", "api", "--include", "--method", method, endpoint]
        payload = None
        if data is not None:
            command.extend(["--input", "-"])
            payload = json.dumps(data).encode()

        for attempt in range(3):
            try:
                result = subprocess.run(command, input=payload, capture_output=True, timeout=60)
                body = _response(result)
                return body if raw else json.loads(body)
            except subprocess.TimeoutExpired:
                error = TemporaryError("GitHub request timed out")
            except TemporaryError as exc:
                error = exc

            delay = error.retry_after if error.retry_after is not None else 2**attempt
            if method != "GET" or attempt == 2 or delay > 10:
                raise error
            time.sleep(delay)

    def run_url(self, run):
        """Return an Actions run URL in this consumer repository."""
        return f"https://github.com/{self.repo}/actions/runs/{int(run)}"

    def _at_ref(self, endpoint, ref):
        """Cache immutable Git objects. Refresh branch names and abbreviated SHAs."""
        if not re.fullmatch("[a-f0-9]{40}", ref):
            return self.request(endpoint)
        if endpoint not in self._immutable:
            self._immutable[endpoint] = self.request(endpoint)
        return self._immutable[endpoint]

    def file(self, path, ref):
        """Read a policy file by its path in the requested revision."""
        return self._at_ref("contents/" + quote(path) + "?" + urlencode({"ref": ref}), ref)

    def parents(self, ref):
        """Keep Git's parent order so the reviewer can verify the base and head."""
        commit = self._at_ref("git/commits/" + quote(ref, safe=""), ref)
        return [parent["sha"] for parent in commit["parents"]]

    def run(self, number):
        """Read the live attempt and conclusion, which can change on rerun."""
        return self.request(f"actions/runs/{int(number)}")

    def artifact(self, art, member):
        """Read one strict JSON member, checking metadata even on a cache hit."""
        if art["expired"] or not 0 < art["size_in_bytes"] <= MAX_ARTIFACT_BYTES:
            raise ValueError("Unavailable or oversized artifact")
        endpoint = f"actions/artifacts/{int(art['id'])}/zip"
        archive = self._immutable.get(endpoint)
        if archive is None:
            archive = self.request(endpoint, raw=True)
        if len(archive) > MAX_ARTIFACT_BYTES:
            raise ValueError("Oversized artifact download")
        digest = art.get("digest")
        if digest and digest != "sha256:" + hashlib.sha256(archive).hexdigest():
            raise ValueError("Artifact digest does not match GitHub metadata")
        self._immutable[endpoint] = archive
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            if bundle.namelist().count(member) != 1:
                raise ValueError("Missing or duplicate artifact member")
            if bundle.getinfo(member).file_size > MAX_ARTIFACT_BYTES:
                raise ValueError("Oversized artifact member")
            return parse_json(bundle.read(member))

    def gate_status(self, head):
        """Latest status for this single context, across all configured CI jobs."""
        for page in range(1, 6):
            statuses = self.request(f"commits/{head}/statuses?per_page=100&page={page}")
            for status in statuses:  # GitHub returns commit statuses newest first.
                if status["context"] == STATUS:
                    return status
            if len(statuses) < 100:
                return None
        raise ValueError("Too many statuses to identify the active collection")

    def status(self, state, verdict, message):
        """Publish a single status pointing to the active review evidence."""
        self.request(
            f"statuses/{state['head']}",
            {
                "state": verdict,
                "context": STATUS,
                "description": message[:140],
                "target_url": state.get("target_url") or self.run_url(state["run"]),
            },
            "POST",
        )
        print(f"{STATUS} on {state['head']}: {verdict} — {message}")
