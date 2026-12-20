# Statement-format registry + personal-context cleanup — design

> Issue: #94 (parent epic #85). Companion plan: `docs/superpowers/plans/2026-12-20-statement-formats-and-privacy-cleanup.md`.

## Problem

1. The public repo carries personal context: the reconcile origin story (a long-unreconciled
   account, a fraudulent check, real dollar gaps), a personal statements folder, and "real
   <bank> data" comments.
2. Statement parsing is hard-wired to two banks inside `reconcile.py`. Supporting another
   bank means editing detection, parsing and filename matching in three places.

## Decisions

1. **Keep bank-specific support; present it as "supported statement formats."** Naming the
   formats a parser reads is a feature, not personal context. Remove only the stories,
   amounts, folder names and "real data" phrasing.
2. **Registry package `ynab_mcp/statement_formats/`.**
   - `base.py`: `StatementInfo`, `StatementParseError`, the `StatementFormat` dataclass and
     shared helpers (`money`, month table).
   - One module per format (`chase.py`, `ally.py`), each exporting a `FORMAT`.
   - `__init__.py`: the ordered `FORMATS` tuple, `get_format(id)`, `detect_format(text)`.
   - `reconcile.py` re-exports `StatementInfo` / `StatementParseError` and keeps
     `parse_statement_text` / `resolve_statement_file` as thin wrappers, so every existing
     import path and the report script keep working.
3. **`StatementFormat` fields:** `id` (the value reported as `bank`, unchanged:
   `"chase"`, `"ally"`), `display_name`, `issuer_markers` (lower-case strings counted to
   detect the issuer), `combined` (one PDF holds several accounts, so the account tail is
   needed and filenames carry no tail), `parse(text, account_tail)`, and
   `claims_filename(name)` (only for formats whose filenames can be recognized without a tail).
4. **Detection generalizes today's rule.** Score each format by how often its markers occur;
   the unique highest non-zero score wins; a tie or no hits raises
   `StatementParseError` listing the supported formats. With two formats this is exactly the
   current behavior (an issuer names itself on every page and mentions the other at most once).
5. **Filename matching generalizes today's rule.** A `combined` format picks files it claims;
   any other format matches the account tail (not inside a longer digit run) on files that no
   combined format claims.
6. **Unknown format id in `resolve_statement_file` now fails hard** (`ValueError` naming the
   supported ids). Today any id other than `"ally"` silently behaves like `"chase"`.
   (Judgment call; the alternative is keeping the silent fallback.)
7. **History:** edit the existing CHANGELOG entry and the 2026-08-29 design spec in place to
   drop the story and amounts; **no git-history rewrite** (decided with the user).

## Out of scope

- New statement formats; changes to drift math or the report's JSON shape.
- Rewriting git history.

## Testing

- Existing `tests/test_reconcile.py` and `tests/test_reconcile_report_script.py` pass unchanged
  in behavior (comments reworded only).
- New `tests/test_statement_formats.py`: registry lists both formats with unique ids;
  `get_format` unknown id raises; detection tie raises naming supported formats; a toy third
  format registered in a test is detected and parsed without touching `reconcile.py`
  (proves "one module + one test" extensibility); `resolve_statement_file` unknown id raises.
