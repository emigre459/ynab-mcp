# Changelog

## 2026-12-03
- feat: approval prompt before every YNAB write (#45) — the four write tools show
  a readable summary, by name and in dollars, and write only on an explicit yes.
  Works on both MCP protocol eras (`InputRequiredResult` on `2026-07-28`,
  `ctx.elicit()` on the handshake era). Decline or cancel writes nothing and
  returns a "Not applied" error. Approvals are single-use, and shown values are
  re-read before writing, refusing if they changed. Clients that can't prompt are
  refused; `YNAB_REQUIRE_WRITE_APPROVAL=false` opts out for unattended runs.

## 2026-12-02
- dev: dev-workflow skills are now vendored from `emigre459/agentic-ai-dev-template`
  v0.4.1 (#66) — installed with `npx skills@1.8.1`, pinned in `skills-lock.json`,
  read-only (customize via `.agents/skill-config/`, `.github/pr-reviewer.json`).
  Adds `upgrade-deps`, `release`, `explain-diff(-merge-review)`, `daily-update`,
  `update-project-memory`, `write-teaching-notebook`. Agent rules aligned with the
  template; ruff `BLE` (no blind excepts) enforced. Local `bugbot-inactive` and
  `pr-only-to-main` rules removed as superseded.
- ci: `.python-version` pins the minor (`3.13`), not a patch — `ubuntu-latest`
  (Ubuntu 26.04) has no 3.13.5 build, so every Python CI job failed at setup.
  `uv_build` moves to the uv 0.13.x line CI installs (`>=0.13.8,<0.14.0`,
  supersedes Dependabot #54); `tests/test_python_pin.py` guards both.

## 2026-11-01
- deps: clear 19 Dependabot security alerts (#89-#107) with patched versions:
  `authlib` 1.7.2 → 1.9.2 (incl. critical GHSA-6v38-4h7w-rj9h, a JWS signature
  verification bypass), `joserfc` 1.7.3 → 1.7.7, `dnspython` 2.8.0 → 2.9.1
  (all transitive), and `pypdf` 6.21.2 → 6.21.4 (direct; floor raised to
  `>=6.21.4`).
- fix: `bulk-manage-transactions` updates no longer clear existing flags —
  every update PATCH used to send `flag_color: null` for an omitted flag,
  which YNAB treats as "remove the flag" (so e.g. a category-only write from
  `categorize-unapproved-transactions` wiped flags). Updates now send only the
  keys the caller supplied; an explicit `flag_color: null` still clears it.
- deps: drop the `update_transactions` SDK workaround (#50) — `ynab>=4.3.0`
  (the upstream 209→200 status-code fix, ynab-sdk-python#34); the update path
  calls `TransactionsApi.update_transactions()` again, pinned by a new
  mock-server integration test that fails on the buggy 4.2.0.

## 2026-10-26
- dev: adopt MCP Inspector v2 for local dev (#44) — `make inspect` launches
  the `@modelcontextprotocol/inspector@latest` web UI against
  `uv run ynab-mcp`; `make inspect-cli` runs a browser-free `tools/list`
  smoke check. Both pass `--protocol-era modern`, since Inspector v2 defaults
  ad-hoc stdio servers to the legacy `2025-11-25` handshake; override with
  `INSPECTOR_ERA=legacy`. README and live-test-kit docs now use the targets.
- deps: upgrade to FastMCP 4 / MCP Python SDK v2 (#43) — `fastmcp>=4.1.4,<5`
  (4.1.4, bringing `mcp` 2.3.0 transitively), lifting the `<4` cap #46 added
  to hold the major bump. No source changes were needed: the upgrade guide's
  audit found nothing to fix. The server now negotiates MCP's modern
  `2026-07-28` protocol revision per connection while still serving
  handshake-era (≤ `2025-11-25`) hosts; the stdio e2e smoke test runs on both
  eras. pytest now fails on any `FastMCPDeprecationWarning`. FastMCP's HTTP
  stack moved from `httpx` to `httpx2`, so `httpx` (unused by this repo) and
  `keyring` drop out of the lock.

## 2026-08-30
- feat: add the `refresh-accounts` skill (#36) — one repeatable ritual that
  first runs `categorize-unapproved-transactions`, then drives a
  statement-driven reconcile checklist over every non-closed account so
  nothing silently drifts (born from a 17-month-unreconciled account that
  hid a fraudulent check and a pile of phantom transactions). Reconciliation is
  anchored to bank statement PDFs as the single source of truth — online
  balances are explicitly distrusted (Chase→YNAB import lag exceeds the
  balance difference), and an account with no statement is skipped-with-reason
  rather than reconciled against a live balance. New pure `ynab_mcp.reconcile`
  module: statement parsing (Chase + Ally) and the anchor-independent
  monthly-net-diff drift method (statement activity vs YNAB cleared activity),
  which is immune to the phantom-entry contamination that poisons
  `current_balance − register`. Adds the read-only
  `scripts/reconcile_report.py` (parses statements via `pypdf`, guides the
  user to reconcile in the YNAB app — it never writes). Adds `pypdf` as a
  dependency.

## 2026-08-01
- feat: add retry/backoff for transient YNAB API failures (#17) — a shared
  `call_with_retry` helper (via `tenacity`) wraps every direct YNAB SDK call
  across all 12 tool modules, retrying 429s (rate limit) and 5xxs with
  exponential backoff, capped at 3 attempts. The two non-idempotent
  create-only call sites (`bulk-manage-transactions`'s create group,
  `manage-scheduled-transaction`'s create) retry 429 only, never 5xx, to
  avoid risking a duplicate real transaction on an ambiguous server error.
  `errors.py` now appends rate-limit context and retry-timing guidance to a
  429's message once retries are exhausted, so a calling agent can inform
  the user rather than surfacing YNAB's raw "Too many requests".
- fix: batch `find-payee-transactions` into a single `list-transactions`
  call instead of one per matched payee (#17) — this N+1 pattern was the
  original trigger for the retry/backoff work above. New optional
  `since_date`/`until_date` parameters let a caller narrow the fetch window
  for budgets with heavy transaction volume.

## 2026-07-14
- feat: add transaction & budget write tools (#12) — four new MCP tools
  gated by `YNAB_READ_ONLY`: `bulk-manage-transactions` (best-effort batch
  create/update/delete, esp. `category_id` changes), `manage-budgeted-amount`
  (assign or move budgeted amounts between categories, with rollback on
  partial move failure), `manage-payees` (rename/merge), and
  `manage-scheduled-transaction` (create/update/delete a recurring
  transaction). All four are always registered; a shared
  `client.require_writable` guard blocks execution (not discovery) when
  read-only. Verified live against a real YNAB budget, which surfaced and
  fixed a real bug in the `ynab` PyPI SDK's `update_transactions` response
  handling (reported upstream:
  [ynab/ynab-sdk-python#33](https://github.com/ynab/ynab-sdk-python/issues/33)).
- feat: add find-amazon-transactions matching tool (#15) — matches YNAB
  transactions against real Amazon order/transaction history (via the
  `amazon-orders` PyPI library) and proposes categorizations with
  confidence/reasoning (exact/near-date/split-shipment/ambiguous), without
  writing anything back to YNAB. Registered only when Amazon credentials
  are configured and a session can be established (fail-soft); a one-time
  `scripts/amazon_login.py` establishes that session, including automatic
  handling of Amazon's JavaScript bot-detection challenges via a headless
  browser. `include_approved` (default off) keeps results focused on
  transactions still needing review.

## 2026-07-13
- feat: add `flag-category-spend` and `analyze-category-trends` MCP tools
  (#13) — single-month overspend/underspend flagging against a
  configurable percentage threshold, and multi-month trend detection for
  a category whose budget keeps rising while still overspent
  (`rising_overspend`) or a category persistently underspent
  (`persistent_underspend`), using a majority-of-months rule so a single
  anomalous month doesn't trigger a false flag
- feat: add `find-payee-transactions` MCP tool (#14) — payee/transaction
  pattern lookup with exact/substring/fuzzy payee matching (handling
  inconsistent YNAB payee naming like "AMZN Mktp" vs "Amazon.com"),
  per-payee stats (transaction count, typical amount, amount range, most
  common category), and a recurring-charge heuristic

## 2026-07-12
- chore: initialize from agentic-ai-powered-repo template
- feat: add core YNAB MCP server foundation (#11) — a FastMCP v3 stdio
  server exposing read-only YNAB data (`list-budgets`, `list-accounts`,
  `list-categories`, `list-transactions`, `get-month-info`, `list-payees`,
  `lookup-entity-by-id`), backed by the official `ynab` PyPI client and
  registered in `.mcp.json` for use from Claude Code
