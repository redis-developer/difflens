"""Trusted review for DiffLens. Candidate paths and code never execute here."""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote, urlencode

import decisions
import evidence
from collector import parse_json, validate_report
from evidence import BOT, Receipts
from github_api import GitHub, GitHubError, NotFound
from routing import COLLECT, affected_prs, collection_pulls, open_pulls, trusted_targets


def review_candidate(pr, state, parents):
    """A result is eligible only for this open PR's exact proposed merge."""
    return (
        pr["state"] == "open"
        and pr["base"]["sha"] == state["base"]
        and pr["base"]["ref"] == state["base_ref"]
        and pr["head"]["sha"] == state["head"]
        and pr["merge_commit_sha"] == state["merge"]
        and parents == [state["base"], state["head"]]
    )


def authorized(actor, permission):
    """Check the editor's immutable identity and exact built-in role."""
    user = permission.get("user") or {}
    return (
        actor.get("type") == "User"
        and type(actor.get("id")) is int
        and actor["id"] == user.get("id")
        and actor["login"] == user.get("login")
        and permission.get("role_name") in ("admin", "maintain")
    )


def require(condition, message):
    """Stop this verification on the first failed invariant."""
    if not condition:
        raise ValueError(message)


def human_allowed(api, actor):
    """Deny missing memberships. Propagate service outages for safe retry."""
    try:
        p = api.request("collaborators/" + quote(actor["login"], safe="") + "/permission")
        return authorized(actor, p)
    except NotFound:
        return False


def target_tip(api, ref):
    """Read the actual target ref independently from cached PR metadata."""
    return api.request("git/ref/heads/" + quote(ref, safe="/"))["object"]["sha"]


def current(api, state):
    """Require live PR, merge parents, target and trusted policy to agree."""
    pr = api.request(f"pulls/{state['pr']}")
    require(pr["base"]["repo"]["full_name"] == api.repo, "Unexpected target repository")
    require(review_candidate(pr, state, api.parents(state["merge"])), "Superseded merge candidate")
    # GitHub can serve an internally consistent PR and merge commit after its target has moved.
    ref = state["base_ref"]
    require(target_tip(api, ref) == state["base"], "Target branch advanced. Update the PR branch.")
    policy = state["base"] if ref == api.default_branch else target_tip(api, api.default_branch)
    require(state["policy"] == policy, "Trusted policy advanced. Refresh the PR.")
    require(state["preview"] == (ref not in trusted_targets(api)), "Target policy changed.")


def passed_on(base, policy):
    """Keep both exact revisions in the status so push jobs need no artifact reads."""
    return f"DiffLens passed on base {base} with policy {policy}"


def invalidate(api, number, expected=None):
    """On a target push, retire a green that no longer describes the open PR's base."""
    pr = api.request(f"pulls/{number}")
    if pr["state"] != "open":
        return
    head = pr["head"]["sha"]
    last = api.gate_status(head)
    if not last or last["state"] != "success" or last["creator"]["id"] != BOT:
        return
    if expected and (head != expected["head"] or last["target_url"] != expected["target_url"]):
        return
    ref = pr["base"]["ref"]
    if expected and ref != expected["base_ref"]:
        api.status(expected, "pending", "PR retargeted. Collect against the new target.")
        return
    if ref not in trusted_targets(api):
        return
    # Read the live ref, not the push payload: an older push can be delivered late.
    base = target_tip(api, ref)
    policy = base if ref == api.default_branch else target_tip(api, api.default_branch)
    if last["description"] != passed_on(base, policy):
        run = int(os.environ["GITHUB_RUN_ID"])
        api.status(
            {"head": head, "run": run, "target_url": last.get("target_url")},
            "pending",
            "Target branch advanced. Update the PR branch to collect again.",
        )


def state_from_collection(api, source, pr):
    """Bind the complete report to independently verified policy and candidate inputs."""
    art = evidence.single_artifact(api, source["id"], evidence.REPORT_ARTIFACT)
    manifest = api.artifact(art, "candidate.json")
    require(
        manifest["pr"] == pr["number"]
        and manifest["head"] == source["head_sha"]
        and manifest["run"] == source["id"]
        and manifest["attempt"] == source["run_attempt"]
        and manifest["repo"] == api.repo,
        "Wrong collection identity",
    )
    state = {k: manifest[k] for k in ("repo", "pr", "run", "base", "head", "merge", "base_ref")}
    state.update(
        attempt=source["run_attempt"],
        number=source["run_number"],
        artifact=art["id"],
        digest=art.get("digest"),
        previous_head=manifest.get("previous_head"),
        policy=manifest["policy"],
        preview=manifest["base_ref"] not in trusted_targets(api),
    )
    current(api, state)
    policy = state["policy"]
    # One immutable Git tree covers each adapter package, including helpers and locks.
    tree = api.request(f"git/trees/{policy}?recursive=1")
    require(not tree["truncated"], "Incomplete policy tree")
    versions = {entry["path"]: entry["sha"] for entry in tree["tree"]}
    caller = versions[COLLECT]
    proposed = api.file(COLLECT, state["merge"])["sha"]
    require(
        proposed == caller or proposed == os.environ.get("APPROVED_COLLECTOR_BLOB"),
        "Collector changes require a pre-approved caller blob on the trusted branch.",
    )
    associations = source.get("pull_requests", [])
    if associations:
        expected = pr["number"], state["head"], state["base_ref"]
        linked = {(p["number"], p["head"]["sha"], p["base"]["ref"]) for p in associations}
        require(expected in linked, "Collector run belongs to a different PR or target")
    registry = parse_json(base64.b64decode(api.file(".github/guardrails.json", policy)["content"]))
    report = validate_report(api.artifact(art, "report.json"), registry)
    state.update(report=report, decisions={}, fingerprints={})
    require(set(manifest["toolchains"]) == set(registry), "Incomplete toolchain identifiers")
    for row in report["checks"]:
        name = row["name"]
        command = registry[name]
        context = {
            "runtime": manifest["toolchains"][name],
            "command": command,
            "adapter": versions[command.removesuffix("/run")],
            "policy": "checkbox-v2",
        }
        state["fingerprints"][name] = decisions.fingerprint(
            api.repo, state["pr"], state["base_ref"], row, context
        )
    return state


AMBIGUOUS_HEAD = "Shared PR head. Push a distinct commit or close the duplicate PR and refresh."


def unique_head(api, state):
    """Statuses belong to the SHA, even when separate branches share it."""
    owners = {p["number"] for p in open_pulls(api) if p["head"]["sha"] == state["head"]}
    if owners == {state["pr"]}:
        return True
    api.status(state, "failure", AMBIGUOUS_HEAD)
    return False


def publish(api, event, locked_pr):
    """Claim the current head before processing a new, ordered collection."""
    trigger = event["workflow_run"]
    lookup_error = None
    try:
        source = api.run(trigger["id"])
    except GitHubError as exc:
        # The GitHub event can identify a newer failed collection, never authorize one.
        source, lookup_error = trigger, exc
    if trigger.get("run_attempt", source["run_attempt"]) != source["run_attempt"]:
        return None
    matches = collection_pulls(api, source)
    pr = next((p for p in matches if p["number"] == locked_pr), None)
    if not pr:
        return None  # Ownership changed while waiting for the lock.
    writer = int(os.environ["GITHUB_RUN_ID"])
    ref = evidence.Pointer(
        writer, locked_pr, source["run_number"], source["id"], source["run_attempt"], "collect"
    )
    head = {"head": source["head_sha"], "run": ref.run, "pr": locked_pr, "target_url": ref.url(api)}
    prior = evidence.pointer(api, api.gate_status(head["head"]))
    if prior and (prior.number, prior.attempt) >= (ref.number, ref.attempt):
        return None
    if len(matches) != 1:
        api.status(head, "failure", AMBIGUOUS_HEAD)
        return None
    api.status(head, "pending", "Validating collection. Edit PR description to refresh if stuck.")
    try:
        if lookup_error:
            raise lookup_error
        if not unique_head(api, head):
            return None
        require(
            source["status"] == "completed"
            and source["conclusion"] == "success"
            and source["run_attempt"] == 1,
            "Collection failed or rerun",
        )
        state = state_from_collection(api, source, pr)
        evidence.begin_snapshot(api, state, ref)
        state["comment"] = 0
        if not state["preview"]:
            if not decisions.pending_names(state):
                return state  # Still store a clean snapshot to break the approval chain.
            state["decisions"] = Receipts(api, locked_pr, human_allowed).reuse(state, prior)
        state["comment"] = api.request(
            f"issues/{state['pr']}/comments", {"body": decisions.render(state)}, "POST"
        )["id"]
        return state
    except evidence.RetryEvidence as exc:
        head["target_url"] = ref._replace(phase=f"retry-{exc.writer}").url(api)
        api.status(head, "pending", str(exc))
        raise
    except Exception:
        head["target_url"] = ref._replace(phase="failed").url(api)
        api.status(
            head, "failure", "Collection failed. Fix input or edit PR description to refresh."
        )
        raise


def hold(api, state, message, *, failed=False):
    """Keep the last committed pointer when an edit cannot advance the report."""
    active = {**state, "target_url": state["expected_url"]}
    api.status(active, "failure" if failed else "pending", message)


def active_generation(api, state, *, final=False):
    """A newer failed collection also supersedes an older decision on the same head."""
    status = api.gate_status(state["head"])
    if not status or status.get("target_url") != state["expected_url"]:
        return False
    try:
        source = api.run(state["run"])
        art = evidence.single_artifact(api, state["run"], evidence.REPORT_ARTIFACT)
    except (NotFound, FileNotFoundError):
        hold(api, state, "Report unavailable. Edit the PR description to refresh.", failed=True)
        return False
    if final:
        params = urlencode({"head_sha": state["head"], "event": "pull_request", "per_page": 100})
        listing = api.request(f"actions/workflows/collect.yml/runs?{params}")
        if listing["total_count"] > len(listing["workflow_runs"]) or any(
            r["run_number"] > state["number"] for r in listing["workflow_runs"]
        ):
            hold(api, state, "Newer or ambiguous collection. Wait for it or update the branch.")
            return False
    return bool(
        art["id"] == state["artifact"]
        and art.get("digest") == state["digest"]
        and source["run_attempt"] == state["attempt"]
        and source["status"] == "completed"
        and source["conclusion"] == "success"
        and status["state"] == "pending"
        and status["creator"]["id"] == BOT
    )


def edit(api, event):
    """Authenticate an edit of this report and credit only its actual sender."""
    actor, note = event["sender"], event["comment"]
    if (
        event["action"] != "edited"
        or "pull_request" not in event["issue"]
        or actor["type"] != "User"
        or note["user"]["id"] != BOT
    ):
        return None
    number = event["issue"]["number"]
    pr = api.request(f"pulls/{number}")
    head = pr["head"]["sha"]
    status = api.gate_status(head)
    ref = evidence.pointer(api, status)
    if not ref or ref.pr != number or ref.phase != "state" or status["state"] != "pending":
        return None
    state = evidence.read_state(api, ref, head)
    if not state:
        api.status(
            {"head": head, "run": ref.run, "target_url": ref.url(api)},
            "pending",
            "Decision evidence unavailable. Edit the PR description to refresh.",
        )
        return None
    if state["preview"] or state["comment"] != note["id"]:
        return None
    evidence.begin_snapshot(api, state, ref)
    if not active_generation(api, state):
        return None
    current(api, state)
    path = f"issues/comments/{state['comment']}"
    live = api.request(path)
    if live["user"]["id"] != BOT or live["issue_url"] != event["issue"]["url"]:
        return None

    # The webhook attributes exactly one transition to its sender. The live body
    # may already contain a later editor's changes, so never credit its checkmarks.
    before = event.get("changes", {}).get("body", {}).get("from")
    choice = decisions.parse_edit(state, before, note["body"])
    unchanged = (live["body"], live["updated_at"]) == (note["body"], note["updated_at"])
    if not choice or not human_allowed(api, actor):
        if unchanged:
            api.request(path, {"body": decisions.render(state)}, "PATCH")
            reason = "Admin or maintainer required" if choice else "Invalid or conflicting edit"
            hold(api, state, f"{reason}. Retry one open action.")
        return None
    name, decision = choice
    if name == "*":
        if not unchanged:
            return None
        selected = decisions.pending_names(state)
    else:
        selected = [name]
        # Accept delayed events only while this exact mark is still on the same report.
        if not unchanged and not decisions.still_selected(state, live["body"], name, decision):
            hold(api, state, "Conflicting edits. Retry on the latest report.")
            return None
    state["observed"] = hashlib.sha256(live["body"].encode()).hexdigest()
    for key in selected:
        state["decisions"][key] = {
            "name": key,
            "choice": decision,
            "login": actor["login"],
            "id": actor["id"],
            "fingerprint": state["fingerprints"][key],
            "run": int(os.environ["GITHUB_RUN_ID"]),
            "comment": note["id"],
            "at": note["updated_at"],
        }
    if decisions.outcome(state) != "pending":
        receipts = Receipts(api, number, human_allowed)
        for key, record in list(state["decisions"].items()):
            if key not in selected and not receipts.valid(record):
                del state["decisions"][key]
                state["notice"] = "Earlier decision expired. Please review open rows."
    return state


def apply(api, state, event):
    """Commit only the prepared revision. A partial selection never clears the gate."""
    current(api, state)
    result = "pending" if state["preview"] else decisions.outcome(state)
    receipts = Receipts(api, state["pr"], human_allowed)
    editor = event.get("sender") if "comment" in event else None
    if editor:
        require(human_allowed(api, editor), "Current editor role changed")
    edits = {}
    run = int(os.environ["GITHUB_RUN_ID"])
    for name, record in state["decisions"].items():
        if record["run"] == run:
            require(editor and editor["id"] == record["id"], "Wrong editor")
            edits[name] = record["choice"]
        elif result != "pending":
            require(receipts.valid(record), "Original decision no longer verifiable")

    if result == "success" and not unique_head(api, state):
        return
    if editor:
        if not active_generation(api, state):
            return
        path = f"issues/comments/{state['comment']}"
        live = api.request(path)
        changed = hashlib.sha256(live["body"].encode()).hexdigest() != state["observed"]
        if changed:
            if result != "pending" or not all(
                decisions.still_selected(state, live["body"], name, choice)
                for name, choice in edits.items()
            ):
                hold(api, state, "Concurrent edit. Retry on the latest report.")
                return
        elif not decisions.has_unverified_marks(state, live["body"]):
            # Never overwrite queued selections before verifying their senders.
            api.request(path, {"body": decisions.render(state)}, "PATCH")
    current(api, state)
    if not active_generation(api, state, final=result == "success"):
        return
    if state["preview"]:
        message = "Preview only. Retarget to a trusted branch."
    elif result == "pending":
        message = "Waiting for remaining guardrail decisions. If stuck, edit the PR description."
    elif result == "success":
        message = passed_on(state["base"], state["policy"])
    else:
        message = "A guardrail was rejected"
    api.status(state, result, message)

    if result == "success":
        # Commit statuses have no atomic compare-and-set with the branch ref.
        # Repair the final GET/POST race immediately, in addition to push fan-out.
        invalidate(api, state["pr"], state)
        unique_head(api, state)


def main(stage):
    """Dispatch one pinned stage. Rerunning a review never replays a human edit."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    api = GitHub(os.environ["GITHUB_REPOSITORY"])
    api.default_branch = api.request("")["default_branch"]
    require(
        event["repository"]["full_name"] == api.repo and os.environ["GITHUB_RUN_ATTEMPT"] == "1",
        "Expected the original run in this repository",
    )
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if stage == "route":
        with open(os.environ["GITHUB_OUTPUT"], "a") as dest:
            print(f"prs={json.dumps(affected_prs(api, event_name, event))}", file=dest)
        return
    output = Path(os.environ["RUNNER_TEMP"]) / evidence.STATE_PREFIX / "state.json"
    if stage == "apply":
        return apply(api, json.loads(output.read_text()), event)

    require(stage == "prepare", "Unknown DiffLens stage")
    number = int(os.environ["DIFFLENS_PR"])
    if event_name == "push":
        target = event["ref"].removeprefix("refs/heads/")
        require(target in trusted_targets(api), "Expected target push")
        return invalidate(api, number)
    if event_name == "workflow_run":
        state = publish(api, event, number)
    else:
        require(
            event_name == "issue_comment" and event["issue"]["number"] == number, "Wrong PR lock"
        )
        state = edit(api, event)
    if state:
        output.parent.mkdir(exist_ok=True)
        output.write_text(json.dumps(state))
        with open(os.environ["GITHUB_OUTPUT"], "a") as dest:
            print(f"state={evidence.STATE_PREFIX}-{int(state['pr'])}", file=dest)


if __name__ == "__main__":
    main(sys.argv[1])
