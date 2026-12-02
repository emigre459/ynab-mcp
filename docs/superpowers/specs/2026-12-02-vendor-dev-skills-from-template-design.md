# Vendor dev skills from the template — design (#66)

Issue: #66 · Epic: #65 · Upstream: `emigre459/agentic-ai-dev-template` (the producer)

## Intent and why

The dev-workflow skills here are hand-copied from the template (July 2026) and have
fallen 4–870 diff lines behind. Switch to the template's mechanical distribution:
skills installed with the `skills` CLI, pinned in `skills-lock.json`, replaced on
update. Later cards add the nightly update PR and the drift check (#67), the
review-gate lanes (#68) and the command gate (#69).

## Goals

1. All template skills installed at `v0.4.1` via the CLI, with `skills-lock.json`
   committed. Product skills (`analyze-budget-trends`,
   `categorize-unapproved-transactions`, `refresh-accounts`) untouched and unlocked.
2. Repo-specific behavior only in extension points: `.github/pr-reviewer.json`
   (`"active": null`, copied from v0.4.1), and `.agents/skill-config/release.md`
   telling the vendored `release` skill to stop: this repo has no release-drafter /
   `release.yml` workflows yet (found in the branch review; builder's call).
3. Rules aligned with the producer:
   - add the shared rules missing locally (`cover-testing-blind-spots`,
     `no-hardcoded-waits`, `no-self-resolve-pr-threads`, `pr-check-scope`,
     `pr-reviewer-auto-trigger`);
   - refresh the ones that differ (`sync-core-dev-skills-upstream`,
     `use-bundled-skill-scripts`, `python/python-best-practices`);
   - add `python/no-blind-except` (and ruff `BLE` in `extend-select`; the code
     already passes) and `python/retries-through-tenacity` (`client.py` is already
     the one tenacity module).
4. **Deprecate local-only duplicates of producer-supplied mechanisms** (user,
   2026-12-02): anything local that syncs skills or duplicates what the producer now
   ships is removed, so only one source of each convention remains.
   - `rules/shared/bugbot-inactive.md` → superseded by `pr-reviewer.json`
     `"active": null` + upstream `pr-reviewer-auto-trigger`.
   - `rules/shared/pr-only-to-main.md` → superseded by upstream `build-from-issue`
     (always opens a PR; never offers "merge locally").
   - Kept: `.claude/hooks/run-tests-on-stop.sh` (byte-identical to the producer's),
     `.claude/hooks/claude_permission_hook.sh` (not a sync mechanism and not
     duplicated upstream; #69 re-evaluates it beside the command gate).
5. AGENTS.md: Rules table and Skills section describe vendored-vs-own skills,
   the lock, extension points, and drop the deprecated rows.
6. `make pr_check` green; `npx skills check` reports no drift.

## Non-goals

- `skills drift` CI job, nightly update workflow, GitHub App (#67); review-gate
  lanes (#68); command-gate hooks (#69).
- `python/tests-no-network`: the code doesn't comply (needs pytest-socket and a
  network-block conftest) → follow-up card, filed during the momentum step.

## Anti-goals

- Hand-editing any vendored skill folder after install (the drift check in #67
  would fail, and edits are lost on update).
- Leaving two sources for one convention (a local rule restating what a vendored
  skill or `pr-reviewer.json` already says).

## Approaches

1. **`skills` CLI pinned to 1.8.1 (chosen)** — the template's own distribution
   path; produces the lock that #67's drift check and nightly update need.
2. Hand-copy the folders — no lock, so no drift check or update PR. Rejected.
3. git subtree — the template doesn't publish skills that way, and the update
   action uses the CLI. Rejected.

## Upstream suggestions

None from local skill edits: since setup, the only local edit to shared skills was
the Bugbot-inactive text (#48), now expressed in `pr-reviewer.json`.

**After the migration** (user, 2026-12-02): file a card on the template repo for
consumer-migration guidance, general enough for repos whose local names don't
match the template's — a coding-agent prompt in the README, or a skill bundling a
script that sweeps skill dirs the way the CLI's validation does. File it last,
using the newly vendored `plan-issues`, run from a checkout of the template repo
(the skill only plans for the repo it runs in).

## Left to the builder

- Exact non-interactive CLI flags (dry-run in a scratch copy first, to confirm how
  the CLI treats the `.claude/skills → ../.agents/skills` symlink).
- AGENTS.md wording, within the repo's existing style.
