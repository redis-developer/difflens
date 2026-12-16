"""Canonical PR comments and deterministic decisions for validated Guardrail reports."""

import hashlib
import json
import re

APPROVE_ALL = "- [ ] ✅ Approve all remaining changes"
CHOICES = ("approve", "reject")


def _json(value):
    """One deterministic, ASCII-only line. Backticks in data cannot close a Markdown fence."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False).replace(
        "`", "\\u0060"
    )


def _identifier(value):
    """Allow only a single Markdown-safe name or commit identifier."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise ValueError("Unexpected identifier in review state")
    return value


def _choice(name, choice, mark=" "):
    """Use the same literal checkbox syntax for rendering and parsing."""
    return f"- [{mark}] {choice.capitalize()} `{name}`"


def _review_rows(state):
    """The collector and publisher already require unique names in report order."""
    return {
        row["name"]: row for row in state["report"]["checks"] if row["result"] == "needs_review"
    }


def pending_names(state):
    """Bulk approval covers exactly the undecided rows with findings."""
    return [name for name in _review_rows(state) if name not in state["decisions"]]


def _finding(change):
    """Keep the before/after pair together when the preview needs truncation."""
    entity = change["entity"]
    kind = entity if re.fullmatch(r"[a-zA-Z0-9_.-]+", entity) else _json(entity)
    label = f"{kind} {_json(change['identity'])}"
    lines = []
    if change["action"] != "add":
        lines.append(f"- {label}: {_json(change['before'])}")
    if change["action"] != "remove":
        lines.append(f"+ {label}: {_json(change['after'])}")
    return "\n".join(lines)


def render(state):
    """Build the entire trusted comment. Completed rows identify their original reviewer."""
    owner, repo = state["repo"].split("/")
    url = f"https://github.com/{_identifier(owner)}/{_identifier(repo)}/actions/runs/{int(state['run'])}"
    rows = _review_rows(state)
    lines = [
        "## Redis Client Guardrails",
        "",
        f"[Full report and collection log]({url}) · Commit `{_identifier(state['head'])[:12]}`",
        "",
    ]
    if any(row["result"] not in ("pass", "needs_review") for row in state["report"]["checks"]):
        return "\n".join([*lines, "Collection failed. Fix the error and collect again."])
    remaining = len(pending_names(state))
    if state.get("notice"):
        lines.extend([f"> {state['notice']}", ""])
    if state.get("preview"):
        lines.extend(["**Preview only.** Retarget to a trusted branch for a new review.", ""])
    elif remaining:
        summary = f"**{remaining} of {len(rows)} awaiting review**"
        lines.extend([summary, "", APPROVE_ALL, "", "---", ""])
    for name, row in rows.items():
        findings = row["diff"]
        count = len(findings)
        title = f"### `{_identifier(name)}` · {count} {'change' if count == 1 else 'changes'}"
        lines.extend([title, "", "<details><summary>View diff</summary>", "", "```diff"])
        budget = 42000 // len(rows)
        shown = 0
        for finding in findings:
            change = _finding(finding)
            budget -= len(change) + 1
            if budget < 0:
                break
            shown += 1
            lines.append(change)
        lines.extend(["```", "", "</details>", ""])
        if shown < count:
            lines.append(
                f"Showing {shown} of {count}. Full diff in the report linked above. "
                "Your decision covers all changes in this Guardrail.\n"
            )
        if state.get("preview"):
            continue
        receipt = state["decisions"].get(name)
        if receipt:
            verb = {"approve": "Approved", "reject": "Rejected"}[receipt["choice"]]
            lines.append(f"**{verb}** by `{_identifier(receipt['login'])}`.")
        else:
            lines.extend(_choice(name, choice) for choice in CHOICES)
        lines.append("")
    return "\n".join(lines)


def parse_edit(state, before, after):
    """Attribute only this event's single selection, even if another edit arrived first."""
    if state.get("preview") or not isinstance(before, str) or not isinstance(after, str):
        return None
    old_lines = before.split("\r\n" if "\r\n" in before else "\n")
    after_lines = after.split("\r\n" if "\r\n" in after else "\n")
    if len(old_lines) != len(after_lines):
        return None
    edits = [(old, new) for old, new in zip(old_lines, after_lines, strict=True) if old != new]
    if len(edits) != 1:
        return None
    old, new = edits[0]
    if new != old.replace("[ ]", "[x]", 1):
        return None
    if old == APPROVE_ALL:
        # A bulk choice binds to exactly the unresolved set the editor saw.
        return ("*", "approve") if "\n".join(old_lines) == render(state) else None

    choices = {_choice(name, c): (name, c) for name in _review_rows(state) for c in CHOICES}
    selected = choices.get(old)
    if not selected or selected[0] in state["decisions"]:
        return None

    # Reconstruct the report as shown to this editor. Other rows may have been
    # checked by someone else or finalized by the bot after the edit was sent.
    visible = state["decisions"].copy()
    checked = set()
    for index, line in enumerate(old_lines):
        control = line.replace("[x]", "[ ]", 1)
        if control not in choices:
            continue
        name, choice = choices[control]
        visible.pop(name, None)
        if line != control:
            if name in checked or name == selected[0]:
                return None
            if name in state["decisions"] and state["decisions"][name]["choice"] != choice:
                return None
            checked.add(name)
            old_lines[index] = control
    return selected if "\n".join(old_lines) == render({**state, "decisions": visible}) else None


def still_selected(state, body, name, decision):
    """Replay only this editor's mark against the live report, ignoring independent clicks."""
    before = body.replace(_choice(name, decision, "x"), _choice(name, decision), 1)
    pending = {key: record for key, record in state["decisions"].items() if key != name}
    return parse_edit({**state, "decisions": pending}, before, body) == (name, decision)


def has_unverified_marks(state, body):
    """Leave queued edits visible until each sender's own event has been verified."""
    lines = set(body.splitlines())
    return any(_choice(name, c, "x") in lines for name in pending_names(state) for c in CHOICES)


def outcome(state):
    """Compute one status from the validated report and verified current decisions."""
    if any(row["result"] not in ("pass", "needs_review") for row in state["report"]["checks"]):
        return "failure"
    choices = []
    for name in _review_rows(state):
        receipt = state["decisions"].get(name)
        if not receipt or receipt["fingerprint"] != state["fingerprints"][name]:
            return "pending"
        choices.append(receipt["choice"])
    return "success" if all(choice == "approve" for choice in choices) else "failure"


def fingerprint(repo, pr, base_ref, row, context):
    """Bind the complete effect to this PR, target, adapter and review policy across rebases."""
    ordered = {**row, "diff": sorted(row["diff"], key=_json)}
    effect = [repo, pr, base_ref, ordered, context]
    return hashlib.sha256(_json(effect).encode("ascii")).hexdigest()


def reusable_decisions(previous, current, role_valid):
    """Reuse matching approvals only after validating the original receipt and current role."""
    if not previous or (previous["repo"], previous["pr"]) != (current["repo"], current["pr"]):
        return {}
    reused = {}
    for name in _review_rows(current):
        receipt = previous["decisions"].get(name)
        if not receipt or receipt["choice"] != "approve":
            continue
        before, after = previous["fingerprints"][name], current["fingerprints"][name]
        if before == after == receipt["fingerprint"] and role_valid(receipt):
            reused[name] = receipt
    return reused
