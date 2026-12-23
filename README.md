# DiffLens

> [!WARNING]
> **Experimental.** The workflows, check format and approval behavior may change
> or be removed without notice. We make no commitment to maintain the current
> implementation or preserve backward compatibility.

## What is this?

DiffLens is a reusable GitHub Actions framework for adding guardrails to
pull requests in any repository. A guardrail is a check for something that
shouldn’t change without someone noticing, such as your dependencies or the
language versions you support. You write a small script in any language that
compares your project before and after a PR and reports what differs.

DiffLens runs your checks on every PR. If nothing differs, the PR passes.
Otherwise, DiffLens posts the differences in a PR comment. A maintainer can
approve or reject each check. The required `DiffLens` status turns green
once all flagged checks are approved. Later commits in the same PR can reuse
approvals for unchanged findings.

[Set up a repository](#set-up-a-repository) · [Add a check](#add-a-check) · [Review a PR](#review-a-pr)

```mermaid
flowchart LR
    PR["Pull request opened or updated"] --> B
    PR --> M
    subgraph Collect ["Step 1: collect (read-only)"]
        B["Target branch (before)"] --> C["Your check scripts"]
        M["Proposed merge (after)"] --> C
        C --> D["Findings: added, removed or modified"]
    end
    D --> Q{"Any findings?"}
    Q -->|no| Pass["Status: passed"]
    Q -->|yes| Comment["Step 2: bot comments on the PR with each diff"]
    Comment --> Maint["Maintainer clicks Approve or Reject per check"]
    Maint --> All{"All decided?"}
    All -->|all approved| Pass
    All -->|any rejected| Fail["Status: failed"]
    All -->|some pending| Wait["Status: pending"]
```

The status check is what you mark as required in branch protection, so a PR
with an undecided or rejected finding can’t merge.

### Approvals carry over to new commits

Each approval is tied to a fingerprint of the findings, repository, PR,
target branch, check code, runtime and review policy. When you push another
commit, the checks run again. DiffLens can reuse an approval if the fingerprint
matches, the decision receipt is available and the reviewer still has permission.
Changed findings need a new decision. Rejections are never reused.

```mermaid
sequenceDiagram
    participant A as Author
    participant G as DiffLens
    participant M as Maintainer
    A->>G: Commit 1 adds a dependency
    G->>M: Finding: dependency added
    M->>G: Approve
    G-->>A: Status passed
    A->>G: Commit 2 fixes a typo, same dependency change
    G-->>A: Same findings, approval reused, status passed
    A->>G: Commit 3 changes the dependency version
    G->>M: Findings differ, new decision needed
    M->>G: Approve
    G-->>A: Status passed
```

### What a check is

DiffLens itself knows nothing about dependencies, Python versions or any
other topic. It only runs your checks and handles the review. A check is any
executable file (a script in any language) that follows one small contract.

```mermaid
flowchart LR
    G["DiffLens"] -->|"runs with 3 arguments"| S["Your check"]
    S -->|"reads"| B["base-dir: target branch checkout"]
    S -->|"reads"| M["merged-dir: proposed merge checkout"]
    S -->|"writes JSON"| O["output-file"]
    O --> G
```

**Input.** The runner starts the executable with three paths, in this order:

```text
<your-check> <base-dir> <merged-dir> <output-file>
```

- `base-dir` is a checkout of the target branch (the "before").
- `merged-dir` is a checkout of the PR merged into it (the "after").
- `output-file` is where the check writes its answer.

Treat both directories as untrusted data. Don’t run code from them.

**Output.** The check writes one JSON object to `output-file` and exits with
code `0`, whether it found something or not:

| Field | Meaning |
|---|---|
| `name` | The check’s name, the same key you registered it under |
| `result` | `"pass"` if before and after are equivalent, `"needs_review"` if a human should look |
| `diff` | The list of differences. Empty when the result is `pass` |

Each entry in `diff` describes one difference:

| Field | Meaning |
|---|---|
| `entity` | The kind of thing that changed, such as `"dependency"` |
| `identity` | Which one, such as `"requests"`. Each `entity` and `identity` pair appears once |
| `action` | `"add"`, `"remove"` or `"modify"` |
| `before` | The old value, or `null` for an `add` |
| `after` | The new value, or `null` for a `remove` |

**What counts as a difference is entirely up to the check.** DiffLens never
looks at your files, only at this JSON. If the check crashes or writes
invalid JSON, collection fails and nobody can approve the PR until it’s fixed.

### Example: "no dependency changes without sign-off"

Say you want a maintainer to review changes to the versions pinned in `requirements.txt`.

This example accepts one exact pin per line, such as `requests==2.32.0`.
Versions must contain only digits separated by dots. Blank lines and full-line
comments are ignored. Package names are case-insensitive, and runs of `-`, `_`
or `.` count as a single hyphen. Duplicate names in either file fail collection,
as do unsupported formats such as version ranges, extras, environment markers,
inline comments and includes.

**1. Write the check.** It’s an executable that follows the contract above,
marked executable with `chmod +x`, and does four things:

1. It takes the three paths from the command line.
2. `read()` validates each pin and builds a `{package: version}` dictionary.
3. It reads that file from `base-dir` (before) and from `merged-dir` (after).
4. For every package whose version differs, it records an `add` (only in
   after), a `remove` (only in before) or a `modify` (in both with different
   versions). It then writes `needs_review` if it recorded anything and
   `pass` otherwise.

The full script is [`examples/dependencies/run`](examples/dependencies/run).
Copy it to `guardrails/dependencies/run` in your repository.

**2. Register it** in `.github/guardrails.json`:

```json
{"dependencies": "guardrails/dependencies/run"}
```

**3. Open a PR** that bumps `requests` from 2.31.0 to 2.32.0 and adds `rich`.
The check sees these two files:

| Target branch (before) | Proposed merge (after) |
|---|---|
| `requests==2.31.0`<br/>`flask==3.0.0` | `requests==2.32.0`<br/>`flask==3.0.0`<br/>`rich==13.7.0` |

It writes this result:

```json
{"name": "dependencies", "result": "needs_review", "diff": [
  {"entity": "dependency", "identity": "requests", "action": "modify",
   "before": "2.31.0", "after": "2.32.0"},
  {"entity": "dependency", "identity": "rich", "action": "add",
   "before": null, "after": "13.7.0"}
]}
```

**4. The bot posts a DiffLens comment** on the PR with the diff in a collapsed section.

```diff
- dependency "requests": "2.31.0"
+ dependency "requests": "2.32.0"
+ dependency "rich": "13.7.0"
```

Below it are **Approve** and **Reject** boxes for the `dependencies` check.
The status stays pending. A maintainer ticks **Approve** and the status turns green.

**5. The author keeps pushing.**

- A commit that only fixes a typo in the docs leaves `requirements.txt`
  alone. The check reports the same two findings, so the approval is reused
  and nobody is asked again.
- A commit that changes `rich` to 13.8.0 produces a different finding. The
  old approval no longer matches, the status goes back to pending, and a
  maintainer has to decide again.
- A PR that doesn’t touch dependencies reports `"result": "pass"` and gets a
  green status with no human involved.

## Set up a repository

You supply the checks. In your repository’s two GitHub Actions files, you only
configure triggers and permissions, then call this repository’s public
reusable workflows with `uses:`. These shared workflows handle collection,
reporting and approvals.

- **Collect** compares the PR’s target branch with the proposed merge. It runs
  checks from your default branch with read-only permissions.
- **Review** verifies the report, shows the findings in one PR comment and
  updates a single commit status as maintainers make decisions.

1. On GitHub.com, allow your repository to use the DiffLens workflows and
   add the two files below at the exact paths shown. Replace `main` with your
   default branch. Choose a reviewed public release and replace both
   `FULL_COMMIT_SHA` placeholders with its 40-character commit SHA.
   The bundled action runs at that same commit. No extra secrets are needed.
2. [Add your first check](#add-a-check) and merge the setup into the default branch.
   The first setup PR may fail collection until the registry exists there.
3. Open a test PR against that branch. Once the status appears, [configure branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule).
   Require `DiffLens` from GitHub Actions and an
   up-to-date branch. Restrict bypass and protect all workflows that can write
   statuses. They share the GitHub Actions identity.

<details>
<summary>Show the two workflow files for your repository</summary>

**`.github/workflows/collect.yml`** runs the shared collector on PR events.

```yaml
name: DiffLens Collection
on:
  pull_request:
    types: [opened, synchronize, reopened, edited]
permissions:
  contents: read
jobs:
  collect:
    uses: redis-developer/difflens/.github/workflows/collect.yml@FULL_COMMIT_SHA
```

**`.github/workflows/review.yml`** calls the shared reviewer when collection
finishes, a comment is edited or the default branch advances. Keep
`workflow_run.workflows` in sync with the collection workflow’s `name`.

```yaml
name: DiffLens Review
on:
  workflow_run:
    workflows: ["DiffLens Collection"]
    types: [completed]
  issue_comment:
    types: [edited]
  push:
    branches: [main]
permissions: {}
jobs:
  review:
    permissions:
      contents: read
      actions: read
      pull-requests: write
      statuses: write
    uses: redis-developer/difflens/.github/workflows/review.yml@FULL_COMMIT_SHA
```

</details>

Require maintainer review for changes to the workflows, registry and checks.
The default branch is trusted automatically. To include a release branch, add
its name to both `on.push.branches` and `jobs.review.with.trusted_targets` in
`review.yml`. Merge queues are unsupported.

## Add a check

Write an executable and register its path in `.github/guardrails.json`. The workflows
stay the same. For example, a check for changes to supported Python versions
could use this entry.

```json
{"python-support": "guardrails/python-support/run"}
```

DiffLens calls the executable with three paths, in this order.

```text
guardrails/python-support/run <base-dir> <merged-dir> <output-file>
```

Treat both directories as untrusted data. Avoid executing PR code from a check.
Keep secrets and personal data out of findings and logs, which are visible
on public repositories. Write one JSON object to the output file. Use the
registry key as `name` and exit with code `0` for both results.

**No changes** — `{"name":"python-support","result":"pass","diff":[]}`

**Changes to review** — include one entry per unique `entity` and `identity` pair.
Use `add` with a null `before`, `remove` with a null `after`, or `modify` with two
different non-null values.

```json
{
  "name": "python-support",
  "result": "needs_review",
  "diff": [
    {"entity": "runtime", "identity": "requires-python", "action": "modify",
     "before": ">=3.10", "after": ">=3.11"}
  ]
}
```

Run `chmod +x guardrails/python-support/run` and commit the script and registry
together. CI tests new checks separately until they merge into the default branch.
If the command fails or its output is missing or invalid, fix the check and
push again. Reviewers can’t approve a collection failure.

## Review a PR

Clean PRs against trusted branches pass automatically. If a check flags changes,
a reviewer with the `admin` or `maintain` role can decide in the PR.

1. Open the latest **DiffLens** bot comment and expand each diff.
2. Select **Approve** or **Reject** for each flagged check, one box at a time.
   **Approve all remaining changes** covers only the undecided checks.
3. Wait for the bot to confirm each choice. Each click runs a short verification
   without rerunning the checks.

The status stays pending until every flagged check has a decision. It then
passes if all were approved and fails if any were rejected. Each new commit
triggers fresh checks. DiffLens can reuse valid approvals for unchanged
findings and context. Rejections require a new decision.

<details>
<summary>What if the review is stuck?</summary>

- **Preview only** — PRs targeting an untrusted branch have no approval controls.
  For stacked PRs, merge the parent first, then retarget and update the child.
- **Target branch changed** — update or rebase the PR branch to collect fresh results.
- **Interrupted run** — edit the PR description to start a new collection.
  DiffLens rejects GitHub’s **Re-run** action.

</details>

<details>
<summary>How do I upgrade DiffLens?</summary>

1. Prepare the new `collect.yml` locally. Review it and run
   `git hash-object .github/workflows/collect.yml` to get its exact file hash.
2. In the first PR, update only `review.yml`. Pin the new release and set
   `jobs.review.with.approved_collector_blob` to that hash. Merge into the default branch.
3. In a second PR, commit the exact reviewed `collect.yml` pinned to the same
   release and remove `approved_collector_blob` from `review.yml`.

</details>

## License

[MIT](LICENSE) © 2026 Redis Ltd.
