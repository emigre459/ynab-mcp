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

Write tools (`bulk-manage-transactions`, `manage-budgeted-amount`,
`manage-payees`, `manage-scheduled-transaction`) are always listed. They refuse
to run while `YNAB_READ_ONLY` is `true` (the default).

### Approving writes

With writes enabled, every write first shows you a readable summary, by name and
in dollars, and runs only if you say yes:

```
Apply 1 change to budget "Example Budget"?

Update transaction (Example Diner, 2026-10-18, -$11.42)
  - Category:  Dining Out  →  Groceries

Nothing is written to YNAB unless you approve.
```

- **No, or dismissing the prompt:** the tool returns a "Not applied" error, and
  nothing is written.
- **Yes:** the server re-reads the values it showed you. If any changed in YNAB
  while the prompt was open, it refuses rather than writing over them.
- **A client that can't show prompts** is refused.
- **Unattended runs:** set `YNAB_REQUIRE_WRITE_APPROVAL=false` to skip approval.
  Only the server's environment can turn it off; no tool call can.

Building the summary makes a few read-only YNAB requests, which count toward
YNAB's limit of about 200 requests an hour.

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
