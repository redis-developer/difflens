"""Map review events to PR numbers before acquiring the per-PR write lock."""

import os
from urllib.parse import urlencode

COLLECT = ".github/workflows/collect.yml"


def trusted_targets(api):
    """Exact release refs come from the trusted review caller, never the PR."""
    extra = os.environ.get("TRUSTED_TARGETS", "").split(",")
    return {api.default_branch, *(branch.strip() for branch in extra if branch.strip())}


def open_pulls(api, **filters):
    """Enumerate every matching open PR, including later pages."""
    page = 1
    while True:
        query = urlencode({"state": "open", **filters, "per_page": 100, "page": page})
        pulls = api.request(f"pulls?{query}")
        yield from pulls
        if len(pulls) < 100:
            return
        page += 1


def collection_pulls(api, source):
    """GitHub can omit run.pull_requests on forks. Match the source repository and head."""
    if (
        source["path"] != COLLECT
        or source["event"] != "pull_request"
        or source["repository"]["full_name"] != api.repo
        or not source["head_repository"]
    ):
        return []
    fork = source["head_repository"]
    branch = f"{fork['owner']['login']}:{source['head_branch']}"
    return [
        pr
        for pr in open_pulls(api, head=branch)
        if pr["head"]["sha"] == source["head_sha"] and pr["head"]["repo"]["id"] == fork["id"]
    ]


def affected_prs(api, event_name, event):
    """Choose locks only. Re-resolve collection ownership after acquiring a lock."""
    if event_name == "workflow_run":
        # Only a lock hint. Publication independently resolves the live source.
        refs = event["workflow_run"].get("pull_requests") or []
        if len(refs) == 1:
            return [int(refs[0]["number"])]
        matches = collection_pulls(api, api.run(event["workflow_run"]["id"]))
        # Publication blocks ambiguous heads; a single worker posts that failure.
        return sorted(pr["number"] for pr in matches)[:1]
    if event_name == "push":
        ref = event["ref"].removeprefix("refs/heads/")
        targets = trusted_targets(api)
        if ref in targets:
            # Default-branch changes also update policy for supported releases.
            affected = targets if ref == api.default_branch else {ref}
            return sorted({pr["number"] for base in affected for pr in open_pulls(api, base=base)})
    return []
