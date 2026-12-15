# AI Agent Instructions — ynab-mcp

> This file is the single source of truth for AI assistants working in this repository.
> Shared cross-cutting rules live in `.agents/rules/` and are NOT duplicated here — treat them as authoritative for their declared scopes.

---

## Rules (read these; do not override them)

All shared, cross-cutting rules live in **`.agents/rules/`** — a platform-agnostic
directory that every coding agent (Claude Code, Cursor, …) must read and follow.
This is our team rule-sharing mechanism: durable conventions belong here, not in
any one developer's local agent memory. See `.agents/rules/shared/default-to-shareable-rules.md`.

Each rule is a Markdown file with frontmatter:
- `description` — one line; use it to judge whether the rule is relevant.
- `appliesTo` — optional glob hint. Map it to your own tool's mechanism (Cursor
  auto-attach `globs:`, Claude Code "load when working on matching files"). When
  absent or `alwaysApply: true`, the rule is relevant to every task.

| File | Applies to | Summary |
|------|-----------|---------|
| `.agents/rules/shared/push-every-commit.md` | always | Push to origin after EVERY commit (`-u` on the first) — the remote branch is the in-flight signal build-from-issue Step 0/11b and parallel sessions read |
| `.agents/rules/shared/sync-core-dev-skills-upstream.md` | `.agents/skills/**` | Vendored skills are read-only — customize via extension points, send skill changes upstream as a PR |
| `.agents/rules/shared/pr-check-scope.md` | always | Full `make pr_check` vs the light check before a PR |
| `.agents/rules/shared/pr-reviewer-auto-trigger.md` | always | Reviewer comes from `.github/pr-reviewer.json`; `"active": null` here = no bot reviewer (Bugbot is off) |
| `.agents/rules/shared/*.md` | always / varies | Git, commit, issue-workflow, and meta conventions — read the directory |
| `.agents/rules/python/uv-python.md` | always | Use `uv` for all Python execution and dependency management |
| `.agents/rules/python/python-best-practices.md` | `**/*.py` | Style, type hints, TDD, API design, docstrings |
| `.agents/rules/python/*.md` (others) | varies | dotenv, library-vs-scripts, no blind excepts (ruff `BLE` in root `pyproject.toml`), retries via tenacity (`client.py`) |

## Project Overview

MCP server for YNAB

This is a **Python backend** project managed with `uv`. Source lives in `src/`,
tests in `tests/`. All quality gates run through the `Makefile`.

### Architecture: `src/ynab_mcp/`

A FastMCP v4 (MCP Python SDK v2) stdio server wrapping the official `ynab`
PyPI client (upgraded from v3 in issue #43). It serves both MCP protocol eras,
negotiated per connection — the modern `2026-07-28` revision and the handshake
era (≤ `2025-11-25`) that older hosts still speak; `tests/test_e2e_server.py`
pins both. `pyproject.toml`'s pytest config turns any
`FastMCPDeprecationWarning` into a test failure, so code can't silently lean
on a deprecated/bridged FastMCP surface (e.g. camelCase `isError` reads). Layout,
established in issue #11 and extended by every later epic-#10 child that adds
tools:

- `config.py` — `Settings.from_env()` reads `YNAB_PAT` (required, fail-hard),
  `YNAB_DEFAULT_BUDGET_ID` (optional), `YNAB_READ_ONLY` (defaults `true`,
  enforced by every write tool via `client.require_writable`),
  `YNAB_REQUIRE_WRITE_APPROVAL` (defaults `true`, see `approval.py`).
  `AmazonSettings.from_env()` reads
  `AMAZON_USERNAME`/`AMAZON_PASSWORD`/`AMAZON_OTP_SECRET_KEY` — fail-**soft**
  (returns `None`, never raises), the deliberate asymmetry with `Settings`:
  Amazon integration is optional server-wide functionality.
- `client.py` — builds the single shared `ynab.ApiClient`; `resolve_budget_id`
  is the only place the public `budget_id` terminology (matches YNAB's
  product UI) translates to the SDK's internal `plan_id` (the `ynab` client
  renamed `Budget`→`Plan` in v4). Never let `plan_id` leak into a public tool
  name/param. `require_writable(settings)` raises `ToolError` when
  `YNAB_READ_ONLY=true`; every write tool's registered closure calls it as
  its first statement, before `resolve_budget_id` and before touching the
  API — write tools are always *registered* (discoverable in both modes),
  only *execution* is gated. `call_with_retry(func, *, include_5xx=True)`
  (issue #17) wraps every direct YNAB SDK call — see "Retry/backoff
  convention" below; any new tool module calling the SDK directly must use
  it.
- `amazon_client.py` — builds the shared `AmazonSession`/`AmazonOrders`/
  `AmazonTransactions` clients when Amazon is configured. Registers
  `amazonorders.contrib.browser.playwright`'s `PlaywrightAcicForm`/
  `PlaywrightJSAuthForm` (requires the `amazon-orders[browser]` extra +
  `uv run playwright install chromium`) so real Amazon logins can clear
  JavaScript bot-detection challenges automatically. Never calls
  `.login()` itself — an MCP tool call can't handle an interactive
  challenge mid-request — but `server.py` calls it once at startup (see
  below); the persisted session from `scripts/amazon_login.py` makes that
  fast (no interactive step) in the common case.
- `amazon_matching.py` — pure, zero-I/O merge-key algorithm joining YNAB
  transactions to Amazon `Transaction` records (exact amount + date-window,
  classified exact/near-date/split-shipment/ambiguous/no-match). No
  dependency on the `ynab` or `amazon-orders` SDKs — both sides are
  pre-converted into small dataclasses by the caller, so it's fully
  fixture-testable.
- `reconcile.py` — pure, zero-I/O statement-parsing + drift logic for the
  `refresh-accounts` skill (same fixture-testable design as `amazon_matching.py`):
  `parse_statement_text` (Chase single-account + Ally combined, keyed by account
  tail), `compute_drift` / `account_drift_from_transactions` (the
  **anchor-independent monthly-net-diff** method — statement activity vs YNAB
  cleared activity over the same period; never `current_balance − register`, which
  phantom composite-id entries contaminate), and `resolve_statement_file` (tolerant
  of Chase's shifting statement-filename conventions). The `refresh-accounts` skill's
  `scripts/reconcile_report.py` owns the PDF (`pypdf`) + YNAB I/O and calls these.
- `errors.py` — `translate_api_exception` maps `ynab.ApiException` →
  `fastmcp.exceptions.ToolError`, carrying YNAB's real error detail, never
  masked. `translate_amazon_exception` does the same for
  `amazonorders.exception.AmazonOrdersError`, with a remediation hint
  pointing at `scripts/amazon_login.py` for auth-specific failures.
- `approval.py` — `require_approval(ctx, settings, *, tool_name, budget_id,
  arguments, pending)` is the human checkpoint in front of every write (issue
  #45). It knows nothing about YNAB; callers describe the write with a
  `PendingWrite(read_state, render)`. The two MCP eras are incompatible:
  `2026-07-28` returns an `InputRequiredResult` and is called again with the
  answer (`ctx.elicit()` raises); the handshake era uses `ctx.elicit()` (the
  result type is rejected). `None` means write; a returned result must be returned
  from the tool; a `ToolError` means not applied. Approvals are single-use on the
  modern era, since the SDK's sealed request state binds tool + arguments and
  expires but is replayable. Values from `read_state` are re-read just before the
  write and any change refuses (keys ending `_name` are display-only). Fails
  closed: only a literal `True` is approval, and clients that can't prompt are
  refused. Only the operator's environment can opt out; never add a per-call bypass.
- `write_summaries.py` — the YNAB side of approval: prompt text and the reads
  behind it, as pure `render_*` functions and `pending_*` builders. Every
  interpolated value goes through `one_line`, so agent-supplied text can't forge
  prompt lines. Lookups are tolerant at prompt time (ids show raw) but the re-check
  fails closed. Prompts must show a write's real effect, including fields the SDK
  clears by sending `null`. Mind YNAB's ~200 requests/hour: names are one list call
  per kind, and more than `_BY_ID_LIMIT` transactions use one `list_transactions`.
- `tools/` — one module per tool group, each with a plain testable function
  plus a thin `@mcp.tool`-registering `register(mcp, client, settings)`
  function (budgets.py's `register` omits `settings` — no default-budget
  concept applies to listing all budgets). A tool module may import and call
  another tool module's plain function directly to reuse existing
  API-calling logic instead of duplicating YNAB SDK calls (`lookup.py`
  imports `parse_month` from `months.py`; `payee_patterns.py` imports
  `list_payees`/`list_transactions` from `payees.py`/`transactions.py` to
  build `find-payee-transactions`, a read-and-aggregate tool with no new
  YNAB API surface of its own; `spend_analysis.py` imports `parse_month`
  from `months.py` and wraps `MonthsApi.get_plan_month` directly to build
  `flag-category-spend` and `analyze-category-trends` — two tools sharing
  one module since both are pure derived-analysis over the same per-month
  category data, with no new API surface beyond what `months.py` already
  calls; `find_amazon_transactions.py` additionally takes the Amazon
  clients and reuses `transactions.py`'s `list_transactions()` rather than
  re-implementing YNAB fetching). Write-tool modules (`transactions_write.py`,
  `budgeted_amount.py`, `payees_write.py`, `scheduled_transactions.py`,
  issue #12) additionally give each registered closure its own
  required-field validation and a `fastmcp.Client`-based closure-dispatch
  test — the underlying plain function alone doesn't exercise that
  branching. Their closures are `async` and follow one gate order:
  `require_writable` → `resolve_budget_id` → field validation →
  `require_approval` → write via `anyio.to_thread` (issue #45). Tests cover
  approve + decline on both eras through the `era_mode` fixture in
  `tests/conftest.py`; tests about something else pass
  `require_write_approval=False`.
  - **`transactions_write.py`'s update path PATCHes only caller-supplied
    keys.** `flag_color` is nullable in YNAB's PATCH schema (explicit null
    clears the flag), so never default omitted update fields to `None` when
    building `SaveTransactionWithIdOrImportId` — that silently wipes flags on
    unrelated updates.
- `server.py` — `build_server()` wires it all together; `list-budgets` is
  registered only when no default budget is configured; all four write
  tools are always registered (see `client.require_writable` above).
  `find-amazon-transactions` is registered only when `AmazonSettings.from_env()`
  succeeds **and** `amazon_session.login()` succeeds at startup (caught and
  logged to stderr on failure, fail-soft — a broken/expired Amazon session
  never takes down the whole YNAB server). `main()` is the `uv run ynab-mcp`
  entry point (`[project.scripts]` in `pyproject.toml`).

### Retry/backoff convention (issue #17)

Every direct YNAB SDK call (`ynab.SomeApi(client).some_method(...)`) must be
wrapped: `response = call_with_retry(lambda: api.some_method(...))`, wrapping
only the network call itself — never the surrounding `try`/`except` or any
`.data.x` extraction. `call_with_retry` retries 429 always (a rate-limit
rejection happens at the gateway, before any write occurs) and retries 5xx
too **unless** `include_5xx=False` is passed explicitly.

**`include_5xx=False` is required at any call site that creates a resource
via a plain POST with no dedup/idempotency key** (e.g. `create_transaction`,
`create_scheduled_transaction`) — a 5xx there is ambiguous about whether the
write already landed server-side, so retrying on 5xx risks creating a
**duplicate real record** in the user's budget. Every other call shape
(GET reads; PATCH/PUT updates or deletes keyed by an existing id, which are
idempotent to resend) uses the default `include_5xx=True`. When adding a new
write tool, classify its call site against this rule before wiring it up —
getting it backwards is a correctness bug with real financial-data
consequences, not just a style nit.

A tool module that only calls another *already-wrapped* tool module's plain
function (e.g. `payee_patterns.py` calling `list_payees`/`list_transactions`,
`find_amazon_transactions.py` calling `list_transactions`) inherits retry
coverage for free and needs no `call_with_retry` of its own.

`errors.py`'s `translate_api_exception` appends rate-limit context and
retry-timing guidance to a 429's message once `call_with_retry`'s attempts
are exhausted — every other status keeps its raw YNAB detail, unchanged.

Design rationale: `docs/superpowers/specs/2026-07-12-core-ynab-mcp-server-design.md`
(core server), `docs/superpowers/specs/2026-07-12-transaction-budget-write-tools-design.md`
(write tools), `docs/superpowers/specs/2026-07-12-find-amazon-transactions-design.md`
(Amazon matching — includes several "Correction from live testing" notes worth
reading before touching this area again: a `grand_total` sign-convention gotcha,
why blank `order_number`s must still be matchable, and the login-at-startup fix),
`docs/superpowers/specs/2026-07-14-retry-backoff-ynab-api-design.md` (retry/backoff
+ the `find-payee-transactions` N+1 fix — includes the full idempotency-safety
reasoning behind the `include_5xx` rule above),
`docs/superpowers/specs/2026-11-01-write-approval-prompt-design.md` (write approval).

### One-time setup for `find-amazon-transactions`

`scripts/amazon_login.py` establishes the persisted Amazon session
out-of-band (interactive; can solve JS challenges via a headless browser).
Run `uv run playwright install chromium` once per machine first. See the
script's docstring and `README.md`'s Setup section.

## Quality Gates

Before opening a PR, run the check `.agents/rules/shared/pr-check-scope.md` requires
(the full `make pr_check` unless the diff qualifies for the light check).

| Command | What it runs |
|---------|--------------|
| `make deps` | Install dependencies |
| `make format` | Auto-format the source tree |
| `make lint` | Format-check + lint + type-check |
| `make tests` | Unit tests |
| `make e2e` | E2E tests (spawns the real `uv run ynab-mcp` stdio subprocess) |
| `make integration` | Integration tests (real `ynab` SDK/HTTP stack against a local mock server, no live YNAB) |
| `make run` | Run the YNAB MCP stdio server (needs a real `YNAB_PAT` in `.env`) |
| `make inspect` | Launch MCP Inspector v2 web UI against the stdio server |
| `make inspect-cli` | Inspector v2 CLI `tools/list` smoke check (no browser) |
| `make coverage` | Tests with an 80% coverage gate |
| `make security` | Dependency / SAST scan |
| `make pr_check` | `lint` + `tests` |
| `make cc` | Launch Claude Code with this repo's settings |

## Skills

Skills live in `.agents/skills/` (Claude Code reads them via the `.claude/skills`
symlink; Cursor natively). Two kinds:

- **Vendored** dev-workflow skills (every entry in `skills-lock.json`) come from
  `emigre459/agentic-ai-dev-template` via the `skills` CLI, pinned to a release tag.
  **Read-only** — updates replace each folder wholesale. Customize through
  `.agents/skill-config/<skill>.md`, `.github/pr-reviewer.json`, this file or
  `.agents/rules/`; changes to a skill itself go upstream as a PR.
- **Repo-owned** product skills (`analyze-budget-trends`,
  `categorize-unapproved-transactions`, `refresh-accounts`): edit normally, keeping
  them harness-agnostic (`.agents/rules/shared/harness-agnostic-skills.md`).

## Hooks

`.claude/hooks/run-tests-on-stop.sh` formats and runs tests when source files change
in a turn. `.claude/hooks/claude_permission_hook.sh` forwards pre-approved Bash
permissions to subagents.

## PR & Commit Guidelines

- Reference the issue in the PR body (`Closes #N`).
- Checkpoint-commit per logical slice (see `.agents/rules/shared/checkpoint-commits.md`).
- Squash-merge only; the `main` ruleset enforces PR review-thread resolution.

## Where LLM instructions live

`CLAUDE.md` imports this file so its contents load into every Claude Code session.
Shared rules live in `.agents/rules/` and are routed from the `## Rules` section
above. Skills live in `.agents/skills/`.
