# Vendor Dev Skills From the Template Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the hand-copied dev skills with the template's v0.4.1 release installed by the `skills` CLI, align rules with the producer, and deprecate local duplicates.

**Architecture:** Config/content migration, no `src/` change. The CLI writes `.agents/skills/<name>/` + `skills-lock.json`; repo-specific behavior moves to `.github/pr-reviewer.json`; rules are copied from the template at the `v0.4.1` tag.

**Tech Stack:** `skills` CLI 1.8.1 via `npx`, uv/ruff/mypy/pytest (`make pr_check`).

**Spec:** `docs/superpowers/specs/2026-12-02-vendor-dev-skills-from-template-design.md`

## Global Constraints

- Source: `emigre459/agentic-ai-dev-template#v0.4.1`; CLI: `skills@1.8.1`; always `DISABLE_TELEMETRY=1`.
- Product skills `analyze-budget-trends`, `categorize-unapproved-transactions`, `refresh-accounts` must be byte-identical before/after and absent from `skills-lock.json`.
- No file inside a vendored skill folder is edited after install.
- Push after every commit (`.agents/rules/shared/push-every-commit.md`).

## Review Focus

- **`.claude/skills` symlink**: the CLI may write a real `.claude/skills/` dir or break the symlink → expect the symlink intact and resolving to `.agents/skills`. Checked in Task 1 Step 3.
- **Stale files in replaced skills**: local-only files left inside a vendored folder would make the drift hash differ → `npx skills check` clean (Task 1 Step 4).
- **Dangling references to deprecated rules**: AGENTS.md, skills, docs still naming `bugbot-inactive.md` / `pr-only-to-main.md` → grep returns only historical docs (Task 3 Step 3).
- **Ruff `BLE` turning lint red**: already verified clean; `make lint` re-confirms (Task 2 Step 3).
- **Untracked junk (`.DS_Store`, `__pycache__`) inside skill dirs** changes the local hash → `git status --porcelain .agents/skills` shows nothing untracked after commit.

---

### Task 1: Install vendored skills with the CLI

**Files:** `.agents/skills/**` (replaced/added by CLI), Create: `skills-lock.json`, Create: `.github/pr-reviewer.json`

- [ ] **Step 1: Dry-run in a scratch copy** — `git worktree add` is unnecessary; `cp -R` the repo (minus `.venv`) to the scratchpad, run `DISABLE_TELEMETRY=1 npx -y skills@1.8.1 add emigre459/agentic-ai-dev-template#v0.4.1 --help` to find non-interactive flags, then the real add there. Expected: 14 skills land under `.agents/skills/`, `skills-lock.json` lists 14 entries with `"ref": "v0.4.1"`, `.claude/skills` still a symlink.
- [ ] **Step 2: Run the same command in the worktree.**
- [ ] **Step 3: Verify** — `test -L .claude/skills && readlink .claude/skills` → `../.agents/skills`; `jq '.skills|keys|length' skills-lock.json` → 14; `jq -r '.skills[].ref' skills-lock.json | sort -u` → `v0.4.1`; `git diff --stat main -- .agents/skills/{analyze-budget-trends,categorize-unapproved-transactions,refresh-accounts}` → empty.
- [ ] **Step 4: Drift check** — `DISABLE_TELEMETRY=1 npx -y skills@1.8.1 check` → no `DRIFT`/`MISSING`.
- [ ] **Step 5: Copy `.github/pr-reviewer.json`** from `git show v0.4.1:.github/pr-reviewer.json` (template clone) unchanged (`"active": null`).
- [ ] **Step 6: Commit + push** — `chore(#66): vendor dev skills from agentic-ai-dev-template v0.4.1`.

### Task 2: Align rules with the producer

**Files:** Create: `.agents/rules/shared/{cover-testing-blind-spots,no-hardcoded-waits,no-self-resolve-pr-threads,pr-check-scope,pr-reviewer-auto-trigger}.md`, `.agents/rules/python/{no-blind-except,retries-through-tenacity}.md`; Modify (overwrite from v0.4.1): `.agents/rules/shared/{sync-core-dev-skills-upstream,use-bundled-skill-scripts}.md`, `.agents/rules/python/python-best-practices.md`; Modify: `pyproject.toml` (`[tool.ruff.lint] extend-select` adds `"BLE"`).

- [ ] **Step 1: Copy the 10 files verbatim** from the v0.4.1 template clone.
- [ ] **Step 2: Fix template-only references** — grep the copied rules for `stacks/python/`, `tests/template/`, `make init`; where a rule's *Enforcement* line points at template paths, leave the rule text as-is (rules are producer-owned) but note mismatches for the AGENTS.md routing row.
- [ ] **Step 3: Verify** — `make lint` → passes with `BLE` selected.
- [ ] **Step 4: Commit + push** — `chore(#66): align agent rules with the template; enforce ruff BLE`.

### Task 3: Deprecate local duplicates

**Files:** Delete: `.agents/rules/shared/bugbot-inactive.md`, `.agents/rules/shared/pr-only-to-main.md`

- [ ] **Step 1: `git rm` both files.**
- [ ] **Step 2: Grep for references** — `grep -rn "bugbot-inactive\|pr-only-to-main" --exclude-dir=.git --exclude-dir=.venv .`
- [ ] **Step 3: Expected** — only hits in AGENTS.md (fixed in Task 4) and historical `docs/superpowers/` files (left as history).
- [ ] **Step 4: Commit + push** — `chore(#66): deprecate rules superseded by the vendored skills`.

### Task 4: AGENTS.md

**Files:** Modify: `AGENTS.md` (Rules table, Skills section, Hooks section unchanged).

- [ ] **Step 1: Rules table** — drop the `push-every-commit`… keep; drop `pr-only-to-main` and `bugbot-inactive` rows; add rows for `pr-check-scope` (always), `pr-reviewer-auto-trigger` (always; `.github/pr-reviewer.json` `"active": null` = no bot reviewer), `sync-core-dev-skills-upstream` (vendored skills read-only), python `no-blind-except`/`retries-through-tenacity`.
- [ ] **Step 2: Skills section** — vendored skills come from the template via `skills-lock.json` (CLI 1.8.1, tag-pinned), are read-only, customized via extension points (`AGENTS.md`, `.agents/rules/`, `.agents/skill-config/<skill>.md`, `.github/pr-reviewer.json`); repo-owned product skills listed by name.
- [ ] **Step 3: Verify** — `make pr_check` → green; `grep -c "" AGENTS.md` under the vendored `update-project-memory` hard cap (150 lines / 9,000 chars): run `python3 .agents/skills/update-project-memory/scripts/check_budget.py AGENTS.md`. If over budget, report to the user (don't trim unrelated content unasked).
- [ ] **Step 4: Commit + push** — `docs(#66): AGENTS.md routes to vendored skills and producer rules`.
