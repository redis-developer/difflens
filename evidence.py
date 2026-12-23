"""Commit statuses point to one trusted snapshot, never to a history search."""

import os
import re
import time
from typing import NamedTuple
from urllib.parse import urlencode

from decisions import reusable_decisions
from github_api import NotFound, TemporaryError

BOT = 41898282
REVIEW = ".github/workflows/review.yml"
REPORT_ARTIFACT = "difflens-report"
STATE_PREFIX = "difflens-state"


class Pointer(NamedTuple):
    writer: int
    pr: int
    number: int
    run: int
    attempt: int
    phase: str

    def url(self, api):
        """Keep the link clickable while recording the exact collection and writer."""
        tag = f"{self.pr}-{self.number}-{self.run}-{self.attempt}-{self.phase}"
        return f"{api.run_url(self.writer)}#difflens-{tag}"


def pointer(api, status):
    """Only accept this repository's canonical Actions links from the Actions bot."""
    if not status or status["creator"]["id"] != BOT:
        return None
    prefix = re.escape(api.run_url(0)[:-1])
    match = re.fullmatch(
        prefix + r"(\d+)#difflens-(\d+)-(\d+)-(\d+)-(\d+)-(state|collect|failed|retry-\d+)",
        status.get("target_url") or "",
    )
    if match:
        return Pointer(*map(int, match.groups()[:5]), match[6])
    return None


def begin_snapshot(api, state, ref):
    """Only replace the exact verified pointer. Preserve its collection identity."""
    writer = int(os.environ["GITHUB_RUN_ID"])
    state["expected_url"] = ref.url(api)
    state["target_url"] = ref._replace(writer=writer, phase="state").url(api)


def single_artifact(api, run, name):
    """Resolve exactly one immutable artifact in one specific Actions run."""
    docs = api.request(f"actions/runs/{int(run)}/artifacts?" + urlencode({"name": name}))
    if docs["total_count"] == 0:
        raise FileNotFoundError("Artifact expired or removed")
    if docs["total_count"] != 1:
        raise ValueError("Expected a single artifact in the exact workflow run")
    art = docs["artifacts"][0]
    if art["name"] != name or art["workflow_run"]["id"] != run:
        raise ValueError("Wrong source artifact")
    if art["expired"]:
        raise FileNotFoundError("Expired artifact")
    return art


def snapshot(api, pr, writer, actor_id=None):
    """Missing evidence reopens review. Outages propagate without revoking choices."""
    try:
        run = api.run(writer)
        # Actions can release the job lock just before the workflow settles.
        for delay in (1, 2):
            if run["status"] == "completed":
                break
            time.sleep(delay)
            run = api.run(writer)
        if not (
            run["path"] == REVIEW
            and run["event"] in ("issue_comment", "workflow_run")
            and run["run_attempt"] == 1
            and run["head_branch"] == api.default_branch
            and (run.get("head_repository") or {}).get("full_name") == api.repo
            and run["repository"]["full_name"] == api.repo
            and run["conclusion"] == "success"
        ):
            return None
        if actor_id is not None and (
            run["event"] != "issue_comment" or run["actor"]["id"] != actor_id
        ):
            return None
        art = single_artifact(api, writer, f"{STATE_PREFIX}-{pr}")
        state = api.artifact(art, "state.json")
    except (FileNotFoundError, NotFound):
        return None
    if state["pr"] != pr or state["repo"] != api.repo:
        raise ValueError("Wrong stored PR")
    return state


def read_state(api, ref, head):
    """Accept only the exact snapshot linked to this head and collection."""
    state = snapshot(api, ref.pr, ref.writer)
    if state and state["target_url"] == ref.url(api) and state["head"] == head:
        return state


class RetryEvidence(TemporaryError):
    """Keep the one verifiable writer across an outage, never scan older history."""

    def __init__(self, writer):
        super().__init__("GitHub unavailable. Edit the PR description to revalidate.")
        self.writer = writer


class Receipts:
    """Validate each original edit and live actor once per verification phase."""

    def __init__(self, api, pr, allowed):
        self.api = api
        self.pr = pr
        self.allowed = allowed
        self.originals = {}
        self.roles = {}

    def reuse(self, state, prior):
        """Read the immediate predecessor or recheck one interrupted approval lookup."""
        head = state["previous_head"] or state["head"]
        if head != state["head"]:
            prior = pointer(self.api, self.api.gate_status(head))
        if not prior or prior.pr != self.pr:
            return {}
        try:
            if prior.phase == "state":
                writer = prior.writer
                old = read_state(self.api, prior, head)
            elif prior.phase.startswith("retry-"):
                writer = int(prior.phase.removeprefix("retry-"))
                old = snapshot(self.api, self.pr, writer)
            else:
                return {}
            if not old or old["preview"]:
                return {}
            return reusable_decisions(old, state, self.valid)
        except TemporaryError as exc:
            raise RetryEvidence(writer) from exc

    def valid(self, record):
        """Check the original decision, editor identity and current role for a single row."""
        key = record["run"], record["id"]
        if key not in self.originals:
            self.originals[key] = snapshot(self.api, self.pr, *key)
        original = self.originals[key]
        if (
            not original
            or original["comment"] != record["comment"]
            or original["decisions"].get(record["name"]) != record
        ):
            return False
        actor = {"type": "User", "id": record["id"], "login": record["login"]}
        if actor["id"] not in self.roles:
            self.roles[actor["id"]] = self.allowed(self.api, actor)
        return self.roles[actor["id"]]
