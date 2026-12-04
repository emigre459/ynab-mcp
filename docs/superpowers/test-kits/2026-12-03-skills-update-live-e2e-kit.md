# Live E2E kit: nightly skills update + required `skills drift` (issue #67)

Everything here runs **after** the #67 PR merges: the setup script refuses until
`main`'s `skills-update.yml` runs in the `skills-update` environment, and only `main`
may use that environment. Run from a checkout of `main` at the repo root.

**Pass = all six steps show their expected result.** Report back any step that
doesn't, with its output.

## 0. Before merge (already automatic)

The PR's CI shows a green `skills drift` job.

## 1. Fetch the v0.5.1 setup script

The vendored copy is v0.4.1 and has no environment support.

```bash
mkdir -p /tmp/skills-setup
gh api "repos/emigre459/agentic-ai-dev-template/contents/.agents/skills/upgrade-deps/scripts/setup_skills_update_app.py?ref=v0.5.1" --jq .content | base64 -d > /tmp/skills-setup/setup_skills_update_app.py
```

## 2. Create the environment and the shared App (you click Create, then Install)

```bash
git switch main && git pull --ff-only
python3 /tmp/skills-setup/setup_skills_update_app.py --repo emigre459/ynab-mcp --name emigre459-skills-update --no-lane
```

- A browser tab opens on GitHub's "Create GitHub App" page. Check the name reads
  `emigre459-skills-update`, then click **Create GitHub App**.
- Next it opens the install page: choose **Only select repositories** and pick
  `ynab-mcp`, then click **Install**. Back in the terminal, press Enter.
- Expected "Done:" lines: `Created the App emigre459-skills-update ...` and
  `Set SKILLS_UPDATE_APP_CLIENT_ID and SKILLS_UPDATE_APP_PRIVATE_KEY on the skills-update environment ...`.
- If it fails with "doesn't run in the skills-update environment": the PR isn't on
  `main` yet. If the name is taken: pick another generic name, and tell me, so I can
  fix the README.

## 3. Verify the environment and secrets

```bash
gh api repos/emigre459/ynab-mcp/environments/skills-update --jq .deployment_branch_policy
gh api repos/emigre459/ynab-mcp/environments/skills-update/deployment-branch-policies --jq '.branch_policies[].name'
gh secret list --env skills-update --repo emigre459/ynab-mcp
gh secret list --repo emigre459/ynab-mcp
```

Expected: `{"custom_branch_policies":true,"protected_branches":false}`, then `main`
only. Both `SKILLS_UPDATE_APP_*` secrets appear in the environment list, and **none**
appear in the repo-level list.

## 4. Run "skills update" by hand

```bash
gh workflow run skills-update.yml --repo emigre459/ynab-mcp
sleep 10; gh run list --workflow skills-update.yml --event workflow_dispatch --repo emigre459/ynab-mcp --limit 1
gh run watch --repo emigre459/ynab-mcp "$(gh run list --workflow skills-update.yml --event workflow_dispatch --repo emigre459/ynab-mcp --limit 1 --json databaseId --jq '.[0].databaseId')"
```

Expected: the run concludes `success`. Check that the listed run started just now: a
nightly run from before step 2 fails ("No SKILLS_UPDATE_APP_CLIENT_ID ...") and is
expected. If the list shows an older run, wait a few seconds and list again.

## 5. The update PR exists and its CI runs

```bash
gh pr list --repo emigre459/ynab-mcp --head skills-update --json number,title,author,autoMergeRequest
```

Expected: one PR titled "Update agent skills", author `app/emigre459-skills-update`,
`autoMergeRequest` not null. Its diff moves `skills-lock.json` refs from `v0.4.1` to
`v0.5.1`. Its checks (`lint`, `tests`, `security`, `skills drift`) start, which proves
the App's push triggers CI (a `GITHUB_TOKEN` push wouldn't).

## 6. Require `skills drift` on the live ruleset (Claude does this with your OK)

```bash
gh api -X PUT repos/emigre459/ynab-mcp/rulesets/18838918 --input .github/repo-settings/ruleset.json --jq '.rules[]|select(.type=="required_status_checks").parameters.required_status_checks[].context'
```

Expected: `lint`, `tests`, `security`, `skills drift`.

## Notes

- The update PR may stay open after its checks pass if Copilot review threads stay
  unresolved (the ruleset requires thread resolution). Letting it skip review is
  #68's skills-update lane, so this doesn't fail #67.
- Open PRs made before this merge never report `skills drift`. After step 6 they
  need main merged in before they can merge.
