# Statement-format registry + personal-context cleanup — plan

> Spec: `docs/superpowers/specs/2026-12-20-statement-formats-and-privacy-cleanup-design.md`. Issue #94.

Stack: none - two small concerns (one refactor, one docs pass), well under the stack signals.

## Task 1 — Registry (TDD)
- RED: `tests/test_statement_formats.py` (registry contents, unknown id, tie/no-hit error,
  toy third format detected + parsed, `resolve_statement_file` unknown id).
- GREEN: create `src/ynab_mcp/statement_formats/{__init__,base,chase,ally}.py`; move parsing
  code verbatim into the format modules; make `reconcile.py` delegate and re-export.
- Verify: `tests/test_reconcile.py`, `tests/test_reconcile_report_script.py` green with no
  assertion changes.

## Task 2 — Personal-context cleanup
- `.agents/skills/refresh-accounts/SKILL.md`: description, overview story, statements-folder
  example, per-format filename notes → "supported statement formats" wording.
- `reconcile_report.py` docstring + `--account-tail` help → "combined statements".
- `CHANGELOG.md` 2026-08-30 entry: drop the story; add a 2026-12-20 entry for this change.
- `docs/superpowers/specs/2026-08-29-refresh-accounts-skill-design.md`: drop story, dollar
  amounts and personal folder; `...-skill-plan.md`: neutral live-test wording.
- `amazon_matching.py:127`, `tests/test_amazon_matching.py:58`, reconcile test comments:
  describe behavior, not "real <bank> data".
- `README.md`: "Supported statement formats" section + how to add one.
- `AGENTS.md`: `reconcile.py` bullet points to the registry (via update-project-memory budget).

## Task 3 — Verify
- Sweep: search the repo for the removed story, amounts, folder name and personal
  names; only the LICENSE copyright line may remain.
- `make pr_check` (diff touches `src/`), `make e2e`.
