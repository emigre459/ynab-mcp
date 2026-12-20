# ynab-mcp

MCP server for YNAB

Python backend managed with `uv`. Run `make deps` then `make pr_check`.

## Setup

1. Copy `.env.example` to `.env` and set `YNAB_PAT` to a YNAB personal
   access token (https://api.ynab.com/#personal-access-tokens).
2. Optionally set `YNAB_DEFAULT_BUDGET_ID` to skip passing a budget id to
   every tool call (this also hides the `list-budgets` tool, since there's
   only one budget context).
3. To use this server from Claude Code, copy `.mcp.json.example` to
   `.mcp.json` and set the `--directory` arg to this repo's absolute path
   on your machine (`.mcp.json` is gitignored — it's machine-specific).
4. Optionally set `AMAZON_USERNAME`/`AMAZON_PASSWORD` (and
   `AMAZON_OTP_SECRET_KEY` if your account uses OTP-based 2FA) to enable
   the `find-amazon-transactions` tool. Then run `uv run playwright install
   chromium` once (handles Amazon's JavaScript-based login challenges) and
   `uv run python scripts/amazon_login.py` to establish a session — see
   that script's docstring for details.

## Running

```bash
make run
# or equivalently:
uv run ynab-mcp
```

This starts the MCP server over stdio. To exercise it with
[MCP Inspector](https://github.com/modelcontextprotocol/inspector):

```bash
make inspect
```

In the Inspector UI: click **Connect**, then **List Tools** — you should
see all 10 tools listed in [Tools](#tools) below (or 9, with `list-budgets`
hidden, if you set `YNAB_DEFAULT_BUDGET_ID`). Run `list-budgets` (or
`list-accounts` with a `budget_id`) and confirm it returns your real YNAB
data, not an error.

For a browser-free smoke check, `make inspect-cli` runs the Inspector's CLI
mode (`--cli --method tools/list`) and prints the tool list as JSON. Both
targets use `@modelcontextprotocol/inspector@latest` so a stale cached v1
isn't picked up, and pass `--protocol-era modern` so the Inspector negotiates
the `2026-07-28` protocol (Inspector v2 otherwise defaults ad-hoc servers to
the legacy `2025-11-25` handshake). The connected server card should read
**MCP 2026-07-28**. To exercise the legacy era instead, run
`make inspect INSPECTOR_ERA=legacy`.

## Tools

Read-only tools, backed by the official `ynab` PyPI client:

- `list-budgets` — every budget the token can access (hidden when
  `YNAB_DEFAULT_BUDGET_ID` is set).
- `list-accounts`, `list-categories`, `list-payees` — enumerate entities in
  a budget.
- `list-transactions` — filterable by account, category, payee, and/or
  date range.
- `get-month-info` — budget totals and category detail for a month.
- `lookup-entity-by-id` — fetch a single account/category/payee/
  transaction/month by id.
- `find-payee-transactions` — search payees by name (exact/substring/fuzzy)
  and summarize each match's transaction patterns (typical amount,
  category, recurring-charge guess).
- `flag-category-spend` — flag categories over/under budget by more than a
  configurable `threshold` (default 10%) for a single month.
- `analyze-category-trends` — walk a trailing window of months
  (`months`, default 6) per category and flag a rising budget that's still
  overspent (`rising_overspend`) or a category persistently underspent
  (`persistent_underspend`), using a majority-of-months rule so one
  anomalous month doesn't trigger a false flag.

Registered only when Amazon credentials are configured:

- `find-amazon-transactions` — matches YNAB transactions against real
  Amazon order/transaction history and proposes categorizations with
  confidence/reasoning. Read-only — never writes a categorization back to
  YNAB.

Write/mutation tools are out of scope for this server (a follow-up card).

### Testing the spend-analysis tools against real data

`flag-category-spend` and `analyze-category-trends` are only meaningfully
verified against a real budget's spending history — unit tests cover the
logic, but not whether it matches what you actually know about your
budget. Via MCP Inspector (or any MCP client pointed at `uv run ynab-mcp`):

1. Call `flag-category-spend` with `month="current"` (or a past month you
   remember overspending in). Confirm the flagged categories and their
   `reason` text match what you know actually happened that month.
2. Call it again with a much higher `threshold` (e.g. `0.99`) and confirm
   fewer/no categories are flagged — sanity-checks the threshold is
   actually applied.
3. Call `analyze-category-trends` with defaults. Confirm any category you
   know has had its budget repeatedly raised while still running over
   shows up as `rising_overspend`, and any category you know sits mostly
   unused shows up as `persistent_underspend`.
4. A category with a genuine one-off anomalous month (e.g. a single large
   purchase) should NOT appear in `analyze-category-trends`'s output
   unless it's a recurring pattern — that's the majority-of-months rule
   working as intended.

## Reconciling against bank statements

The `refresh-accounts` skill reconciles each account against its bank statement
PDF (never a live online balance), using
`.agents/skills/refresh-accounts/scripts/reconcile_report.py`. Statement text is
parsed by a registry of supported formats in `src/ynab_mcp/statement_formats/`.

### Supported statement formats

| Format id | Issuer | Kind | Filename match |
|-----------|--------|------|----------------|
| `chase` | Chase | Single account per PDF | Account's last four digits in the filename |
| `ally` | Ally | Combined: several accounts per PDF (pass `--account-tail`) | `ally` or `mon_dd_yyyy_statement` in the filename |

The format is detected from the statement text itself: the issuer whose own name
appears most often wins, so a one-off transfer line naming another bank doesn't
confuse it.

### Adding a format

1. Add `src/ynab_mcp/statement_formats/<bank>.py` exporting `FORMAT`, a
   `StatementFormat` with an `id`, the lower-case `issuer_markers` the bank prints
   on every page, whether it is `combined`, a `parse(text, account_tail)` that
   returns a `StatementInfo`, and (combined formats only) `claims_filename`.
2. Add it to `FORMATS` in `src/ynab_mcp/statement_formats/__init__.py`.
3. Add a test with **synthetic** statement text that mirrors the layout's key
   lines (never a real statement): see `tests/test_reconcile.py` for the pattern.

No change to `ynab_mcp.reconcile` or the report script is needed.

## Keeping the agent skills up to date

The dev-workflow skills in `.agents/skills/` listed in `skills-lock.json` are
vendored from [`emigre459/agentic-ai-dev-template`](https://github.com/emigre459/agentic-ai-dev-template)
and pinned to a release tag. Two pieces keep them current and unedited:

- **Nightly update PR** (`.github/workflows/skills-update.yml`): every night,
  after any merge to `main` that changes `skills-lock.json`, and on demand from
  the Actions tab ("skills update" → Run workflow), it opens or refreshes one
  "Update agent skills" PR that moves tag-pinned skills to the template's newest
  release. It turns on auto-merge, so the PR lands once its required checks pass,
  and closes itself when `main` already has the updates. It pushes as the shared
  `emigre459-skills-update` GitHub App, whose secrets
  (`SKILLS_UPDATE_APP_CLIENT_ID`, `SKILLS_UPDATE_APP_PRIVATE_KEY`) live in the
  `skills-update` environment, which only `main` may use.
- **`skills drift` check** (a required job in `ci.yml`): fails any PR where a
  vendored skill no longer matches its `computedHash` in `skills-lock.json`. To
  fix it, revert the edit and put repo-specific behavior in
  `.agents/skill-config/<skill>.md`, `.agents/rules/` or `AGENTS.md`; changes to
  a skill itself go upstream as a PR to the template. To reproduce locally, first
  `git clean -n .agents/skills`: an untracked file (e.g. `.DS_Store`) inside a
  skill folder changes its hash.

Both workflows call the template's actions at a fixed tag (currently `v0.5.1`).
A skills update never rewrites them: when moving to a newer tag, recopy
`skills-update.yml` from that tag and redo its one `uses:` line.

### Onboarding another consumer repo onto the shared App

`emigre459-skills-update` is one App shared by all of the owner's consumer repos.
The setup script's `--existing-app` option only works for org repos (it shares
org secrets), so a personal repo is onboarded by hand:

1. **Install the App on the repo:** open
   `https://github.com/apps/emigre459-skills-update/installations/new` (the App is
   private, so only its owner sees this page) → Configure → add the repo under
   "Only select repositories".
2. **Add the workflows:** copy `.github/workflows/skills-update.yml` and the
   `skills-drift` job from this repo's `ci.yml` (keep its `pull_request`,
   `push` to `main` and `merge_group` triggers).
3. **Create the environment** once step 2 is merged (the script refuses until
   the default branch's `skills-update.yml` runs in the environment): from the
   new repo's checkout, run the template's setup script with `--environment-only`
   (v0.5.0 or later; it creates the `skills-update` environment limited to the
   default branch):

   ```bash
   python3 .agents/skills/upgrade-deps/scripts/setup_skills_update_app.py \
     --repo <owner>/<repo> --environment-only
   ```

   A repo whose `skills-lock.json` is still on v0.4.x vendors a script without
   `--environment-only`. Fetch the v0.5.1 copy and run that instead:

   ```bash
   gh api "repos/emigre459/agentic-ai-dev-template/contents/.agents/skills/upgrade-deps/scripts/setup_skills_update_app.py?ref=v0.5.1" \
     --jq .content | base64 -d > /tmp/setup_skills_update_app.py
   python3 /tmp/setup_skills_update_app.py --repo <owner>/<repo> --environment-only
   ```

4. **Set the environment secrets** (each command prompts for the value). The
   Client ID is on the App's settings page (`Iv23li...`, not the numeric App
   ID); generate a new private key there and paste the `.pem` contents:

   ```bash
   gh secret set SKILLS_UPDATE_APP_CLIENT_ID --env skills-update --repo <owner>/<repo>
   gh secret set SKILLS_UPDATE_APP_PRIVATE_KEY --env skills-update --repo <owner>/<repo>
   gh secret list --env skills-update --repo <owner>/<repo>
   ```

5. **Require the check and prove it:** add `skills drift` to the `main`
   ruleset's required checks, then run "skills update" once from the Actions
   tab after the workflow is on `main`.
