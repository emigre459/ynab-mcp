# Nightly skills update + required `skills drift` check — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A nightly auto-merging "Update agent skills" PR plus a required `skills drift` CI check, powered by one shared consumer GitHub App.

**Architecture:** Two thin caller workflows/jobs that `uses:` the template's released composite actions at v0.5.1; App and `skills-update` environment created out-of-band with the template's v0.5.1 setup script; ruleset JSON committed now, applied live after merge.

**Tech Stack:** GitHub Actions, GitHub Apps, repository rulesets, `gh` CLI.

**Spec:** `docs/superpowers/specs/2026-12-03-skills-update-and-drift-check-design.md`

Stack: none - docs/config-only work (three config files + README; nothing to layer).

## Global Constraints

- Template actions pinned at `@v0.5.1`: `emigre459/agentic-ai-dev-template/.github/actions/skills-update@v0.5.1` and `.../skills-drift@v0.5.1`.
- `skills-lock.json` is NOT touched.
- App name `emigre459-skills-update`; secrets `SKILLS_UPDATE_APP_CLIENT_ID` + `SKILLS_UPDATE_APP_PRIVATE_KEY` live only in the `skills-update` environment (default-branch-only policy), never at repo level.
- No `.github/skills-update-lane.json` (that is #68): setup script runs with `--no-lane`.
- Live ruleset is changed only after merge, with the owner's OK.

## Review Focus

- A PR from a fork or an old branch whose `ci.yml` lacks the job never reports `skills drift`: applying the ruleset live before merge would block #59–#63 → deferred to post-merge (Task 3).
- An untracked file (`.DS_Store`) inside `.agents/skills/` makes a local drift check fail where CI passes → verify on CI, not locally (Task 1).
- Half-configured App (only one secret set) makes the nightly fail loudly → Task 3 verifies both secrets with `gh secret list --env skills-update`.
- Secrets accidentally set at repo level would let any branch mint the bot token → Task 3 verifies `gh secret list` (repo level) is empty of `SKILLS_UPDATE_*`.
- Workflow dispatch from this branch is refused by the environment → the end-to-end run happens post-merge (Task 3 step 5).

---

### Task 1: Caller workflow + `skills drift` CI job + ruleset

**Files:**
- Create: `.github/workflows/skills-update.yml`
- Modify: `.github/workflows/ci.yml` (`on:` block; new job)
- Modify: `.github/repo-settings/ruleset.json` (`required_status_checks`)

- [ ] **Step 1:** Fetch the template's `.github/workflows/skills-update.yml` at `v0.5.1` verbatim; change only the `uses: ./.github/actions/skills-update` line to the `@v0.5.1` remote action (unquoted). Drop the "`make init` rewrites…" comment lines, which don't apply here.
- [ ] **Step 2:** In `ci.yml`, add `merge_group:` to `on:` and a job `skills-drift` with `name: skills drift`: `actions/checkout@v7`, `actions/setup-node@v7` (`node-version: "22"`), then the `skills-drift@v0.5.1` action.
- [ ] **Step 3:** Append `{"context": "skills drift", "integration_id": 15368}` to `ruleset.json`'s `required_status_checks`.
- [ ] **Step 4:** Verify: `python3 -c 'import yaml,sys;[yaml.safe_load(open(f)) for f in sys.argv[1:]]' .github/workflows/*.yml` and `python3 -m json.tool .github/repo-settings/ruleset.json` exit 0; `actionlint` too if installed.
- [ ] **Step 5:** Commit + push; then `gh run list --branch <branch> --workflow ci` → the `skills drift` job concludes `success`.

### Task 2: README — "Staying up to date"

**Files:** Modify: `README.md`

- [ ] **Step 1:** Add a section covering: the nightly PR (schedule, auto-merge, closes when stale), the `skills drift` check and what to do when it fails (move edits to `.agents/skill-config/`, upstream PR), and **onboarding another personal consumer repo onto `emigre459-skills-update`**: (1) install the App on the repo from its settings page; (2) copy the two workflows; (3) `python3 setup_skills_update_app.py --repo <owner/name> --environment-only` (v0.5.1 script); (4) `gh secret set SKILLS_UPDATE_APP_CLIENT_ID --env skills-update --repo <owner/name>` and the same for `SKILLS_UPDATE_APP_PRIVATE_KEY` (a new private key from the App's settings page); (5) dispatch "skills update" once. State that `--existing-app` refuses personal repos, hence the manual path.
- [ ] **Step 2:** Commit + push.

### Task 3: App + environment (human-in-loop; no repo files; ALL post-merge)

> Found while executing: the v0.5.1 setup script checks that `skills-update.yml`
> **on the default branch** runs in the `skills-update` environment before it
> creates the environment or the App, and refuses otherwise. So every step below
> runs after this PR merges.

- [ ] **Step 1:** Fetch the v0.5.1 `setup_skills_update_app.py` into the scratchpad; read it in full before running.
- [ ] **Step 2:** Run it with `--repo emigre459/ynab-mcp --name emigre459-skills-update --no-lane`; the owner clicks Create, then Install.
- [ ] **Step 3:** Verify: `gh api repos/emigre459/ynab-mcp/environments/skills-update` shows a protected-branches-only policy; `gh secret list --env skills-update` lists both secrets; repo-level `gh secret list` has no `SKILLS_UPDATE_*`.
- [ ] **Step 4:** `gh workflow run "skills update"`; the run succeeds and opens the "Update agent skills" PR (v0.4.1 → v0.5.1).
- [ ] **Step 5 (owner OK):** apply `ruleset.json` to ruleset 18838918 (`gh api -X PUT repos/emigre459/ynab-mcp/rulesets/18838918 --input .github/repo-settings/ruleset.json`) and confirm `skills drift` is listed.
