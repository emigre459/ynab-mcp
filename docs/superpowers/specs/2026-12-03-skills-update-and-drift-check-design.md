# Nightly skills update + required `skills drift` check (issue #67)

Short design (small change). Parent epic: #65.

## Intent

Vendored dev skills move forward on their own (a nightly "Update agent skills" PR
that auto-merges), and CI fails any PR that hand-edits a vendored skill. ynab-mcp is
the first consumer of one shared consumer GitHub App; the README tells the owner how
to onboard the next consumer repo.

## Goals / non-goals

- Goals: caller workflow, `skills drift` CI job, ruleset requires it, shared App
  installed with its secrets in the `skills-update` environment, README onboarding
  section, a manual "skills update" run succeeds.
- Non-goals: review-gate lanes and `.github/skills-update-lane.json` (#68);
  re-pinning `skills-lock.json` (left at v0.4.1 on purpose); the open Dependabot
  security bumps (separate session).
- Anti-goal: secrets at repo level (any branch could mint the bot's token).

## Decisions (user, read-back 2026-12-03)

- Template actions pinned at **v0.5.1**, not the card's v0.4.1: v0.4.1's workflow has
  no `environment:` block and its setup script has no `--environment-only`, which the
  card's own criteria need. Both tags pin skills CLI 1.8.1, so the drift check reads
  the v0.4.1 lock fine.
- `skills-lock.json` stays at v0.4.1, so the first manual run opens a real
  v0.4.1 → v0.5.1 update PR as the end-to-end proof.
- App name: `emigre459-skills-update` (bot login `emigre459-skills-update[bot]`).

## Approaches

1. **Chosen:** run the upstream **v0.5.1** `setup_skills_update_app.py` (fetched to
   scratch and read before running) with `--name emigre459-skills-update --no-lane`:
   creates the environment (default branch only), the owner clicks Create + Install,
   secrets land in the environment.
2. Vendored v0.4.1 script, then move the secrets into the environment: double work,
   secrets briefly at repo level.
3. Hand-create the App in the UI: more clicks, more ways to get permissions wrong.

## Design

1. `.github/workflows/skills-update.yml`: copy of the template's v0.5.1 workflow with
   its `uses: ./.github/actions/skills-update` line changed to
   `emigre459/agentic-ai-dev-template/.github/actions/skills-update@v0.5.1`.
2. `.github/workflows/ci.yml`: add `merge_group` to `on:`; add job `skills-drift`
   (`name: skills drift`): checkout, setup-node 22,
   `emigre459/agentic-ai-dev-template/.github/actions/skills-drift@v0.5.1`.
3. `.github/repo-settings/ruleset.json`: add required check `skills drift`
   (integration 15368, GitHub Actions). Applied to the live ruleset **after merge**,
   with the owner's OK: applying it earlier blocks the open PRs (#59–#63), whose
   `ci.yml` never reports the check.
4. README: "Staying up to date" section — what the nightly PR does, the drift check,
   and onboarding another personal consumer repo onto the shared App (install the App
   on the repo; run the setup script with `--environment-only`; set
   `SKILLS_UPDATE_APP_CLIENT_ID` and `SKILLS_UPDATE_APP_PRIVATE_KEY` with
   `--env skills-update`), noting `--existing-app` refuses personal repos.

## Verification

- Before merge: CI's `skills drift` job is green on this PR.
- After merge (the setup script refuses until `main`'s workflow uses the environment,
  and only `main` may use it): run the setup script; the environment exists with a
  default-branch-only policy; `gh secret list --env skills-update` shows both secrets;
  dispatch "skills update"; it
  succeeds and opens the "Update agent skills" PR. Then apply the ruleset.

## Left to the builder

Exact README wording and placement; job ordering in `ci.yml`.
