# Live E2E kit — statement-format registry (#94)

**What this proves:** moving statement parsing into `ynab_mcp.statement_formats` changed
nothing for real statements. The same PDF gives the same report on `main` and on this
branch, and the same files are picked from your statements folder.

**Pass:** for every statement you try, the two JSON reports are identical, and step 3 picks
the same file on both branches.

You need: your `.env` (with `YNAB_PAT`), one recent statement PDF per format you use, and
the budget and account ids for those accounts (`list-accounts` gives them).

## 1. Get the branch

```bash
cd <repo-root>
git fetch origin 94-generalize-statement-parsing
git switch main && git pull --ff-only
```

## 2. Same report on `main` and on the branch

Set these once per account (`ACCOUNT_TAIL` only for combined statements; leave it empty
otherwise):

```bash
BUDGET_ID=<budget-id>
ACCOUNT_ID=<account-id>
STATEMENT=<path-to-statement.pdf>
ACCOUNT_TAIL=<last-4-or-empty>
TAIL_ARG=${ACCOUNT_TAIL:+--account-tail $ACCOUNT_TAIL}
```

```bash
git switch main
uv run python .agents/skills/refresh-accounts/scripts/reconcile_report.py --budget-id "$BUDGET_ID" --account-id "$ACCOUNT_ID" --statement "$STATEMENT" $TAIL_ARG 2>/dev/null > /tmp/report-main.json
git switch 94-generalize-statement-parsing
uv run python .agents/skills/refresh-accounts/scripts/reconcile_report.py --budget-id "$BUDGET_ID" --account-id "$ACCOUNT_ID" --statement "$STATEMENT" $TAIL_ARG 2>/dev/null > /tmp/report-branch.json
diff /tmp/report-main.json /tmp/report-branch.json && echo "IDENTICAL"
```

Expected: `IDENTICAL`, and `"status": "ready"` with the right `bank` id in the report.
Repeat for one account of each format you use (single-account and combined).

## 3. Same file picked from your statements folder

On each branch, with `YNAB_STATEMENTS_DIR` pointing at your statements folder:

```bash
uv run python -c "import os; from pathlib import Path; from ynab_mcp.reconcile import resolve_statement_file as r; files=[p.name for p in Path(os.environ['YNAB_STATEMENTS_DIR']).iterdir()]; print(r('chase', '<tail>', files)); print(r('ally', '<tail>', files))"
```

Expected: the same two filenames on `main` and on the branch (the newest statement for
each account).

## If something differs

- **Different JSON:** paste both files' `bank`, `account_tail`, `statement_period` and
  balances (redact the tail if you like). The likely cause is detection: check which
  issuer names appear in the PDF text.
- **`Unrecognized statement format`** on the branch only: a tie in issuer-name counts that
  `main` resolved differently. Report the counts of each issuer's name in the text.
- **`Unknown statement format`** from step 3: a format id typo. Supported ids are `chase`
  and `ally`.

Switch back when done: `git switch main`.
