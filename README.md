# Redis Client Guardrails

> [!WARNING]
> **Experimental.** The workflows, check format and approval behavior may change
> or be removed without notice. We make no commitment to maintain the current
> implementation or preserve backward compatibility.

Redis Client Guardrails flags PR changes that need a maintainer’s review, such
as a new dependency or a change to supported Python versions.

Your client supplies the checks. In the client’s two GitHub Actions files,
you only configure triggers and permissions, then call this repository’s
public reusable workflows with `uses:`. These shared workflows handle
collection, reporting and approvals.

- **Collect** runs checks from your default branch with read-only permissions.
  Each check compares the PR’s target branch with the proposed merge and
  writes one JSON file describing the changes. Guardrails validates the
  results and combines them into a single report.
- **Review** verifies the report, shows the findings in one PR comment and
  updates a single commit status as maintainers make decisions.

[Set up a repository](#set-up-a-repository) · [Add a check](#add-a-check) · [Review a PR](#review-a-pr)

## Set up a repository

1. On GitHub.com, allow your client to use this repository’s workflows and
   add the two files below at the exact paths shown. Replace `main` with your
   default branch. Choose a reviewed public release and replace both
   `FULL_COMMIT_SHA` placeholders with its 40-character commit SHA.
   The bundled action runs at that same commit. No extra secrets are needed.
2. [Add your first check](#add-a-check) and merge the setup into the default branch.
   The first setup PR may fail collection until the registry exists there.
3. Open a test PR against that branch. Once the status appears, [configure branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule).
   Require `Redis Client Guardrails` from GitHub Actions and an
   up-to-date branch. Restrict bypass and protect all workflows that can write
   statuses. They share the GitHub Actions identity.

<details>
<summary>Show the two client workflow files</summary>

**`.github/workflows/collect.yml`** runs the shared collector on PR events.

```yaml
name: Guardrails collection
on:
  pull_request:
    types: [opened, synchronize, reopened, edited]
permissions:
  contents: read
jobs:
  collect:
    uses: redis-developer/redis-client-guardrails/.github/workflows/collect.yml@FULL_COMMIT_SHA
```

**`.github/workflows/review.yml`** calls the shared reviewer when collection
finishes, a comment is edited or the default branch advances. Keep
`workflow_run.workflows` in sync with the collection workflow’s `name`.

```yaml
name: Guardrails review
on:
  workflow_run:
    workflows: ["Guardrails collection"]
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
    uses: redis-developer/redis-client-guardrails/.github/workflows/review.yml@FULL_COMMIT_SHA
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

Guardrails calls the executable with three paths, in this order.

```text
guardrails/python-support/run <base-dir> <merged-dir> <output-file>
```

Each check decides how to compare the two directories. For example, a check
can read `requires-python` directly from each version of `pyproject.toml`,
or use an external tool to generate and compare two text reports.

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

1. Open the latest bot comment and expand each diff.
2. Select **Approve** or **Reject** for each flagged check, one box at a time.
   **Approve all remaining changes** covers only the undecided checks.
3. Wait for the bot to confirm each choice. Each click runs a short verification
   without rerunning the checks.

The status stays pending until every flagged check has a decision. It then
passes if all were approved and fails if any were rejected. Each new commit
triggers fresh checks. Guardrails can reuse valid approvals for unchanged
findings and context. Rejections require a new decision.

<details>
<summary>What if the review is stuck?</summary>

- **Preview only** — PRs targeting an untrusted branch have no approval controls.
  For stacked PRs, merge the parent first, then retarget and update the child.
- **Target branch changed** — update or rebase the PR branch to collect fresh results.
- **Interrupted run** — edit the PR description to start a new collection.
  Guardrails rejects GitHub’s **Re-run** action.

</details>

<details>
<summary>How do I upgrade Guardrails?</summary>

1. Prepare the new `collect.yml` locally. Review it and run
   `git hash-object .github/workflows/collect.yml` to get its exact file hash.
2. In the first PR, update only `review.yml`. Pin the new release and set
   `jobs.review.with.approved_collector_blob` to that hash. Merge into the default branch.
3. In a second PR, commit the reviewed `collect.yml` and remove the temporary
   `approved_collector_blob` setting from `review.yml`.

</details>

## License

[MIT](LICENSE) © 2026 Redis Ltd.
