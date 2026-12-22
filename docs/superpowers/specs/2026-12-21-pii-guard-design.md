# PII guard — design

Issue: #83 · Epic: #85 (Public release readiness)

## Intent

ynab-mcp is a public repo that we want other people to use and contribute to. It is
built against real household budgets, so real personal financial data (statement text,
account numbers and last-4s, account-holder names, budget names, merchants, balances)
can leak into test fixtures, specs, docs, or issue/PR text. CodeQL and GitHub secret
scanning only look for credentials and code vulnerabilities, not PII. This design adds
a layered guard so that leaks are caught before they land, or flagged quickly when they
land in text we can't block (issue and PR bodies).

## Goals

- Block commits and merges that add known-sensitive strings or realistic account/card/
  routing numbers, or (in CI) person names, addresses, phones or emails that aren't on
  the synthetic-data allowlist.
- Flag (comment + label, never edit) PII pasted into issues, PRs and comments, and
  notify the maintainer.
- **Never echo a matched value** anywhere: terminal, CI log, or GitHub comment. Report
  `file:line`, the rule id, and at most a masked hint (e.g. length, last character class).
- **One source of truth per list**, so nothing drifts:
  - the private denylist: one local file (`PII_DENYLIST_FILE`); the GitHub secret is
    only ever written from it, and a fingerprint check catches drift both ways;
  - the synthetic allowlist: `.pii-allowlist`, read by every layer (including the
    gitleaks layer, whose allowlist is generated from it at run time);
  - the pattern rules: `.gitleaks.toml`.
- Existing fixtures and docs pass on day one (baseline run is clean).

## Non-goals

- Scanning or rewriting git history. Only new changes are checked. A one-off history
  scan can be a follow-up card if wanted.
- Editing or hiding issue/PR text automatically.
- Catching PII inside binary files (PDFs, images).
- Scanning the shipped package at runtime. This is repo hygiene tooling, not a
  product feature.

## Anti-goals (a failure even if it "works")

- Any layer printing the sensitive value it found (it would just move the leak into a
  public CI log or comment).
- A guard so noisy that contributors learn to bypass it (`--no-verify`, giant
  allowlists). Presidio's precision on code and docs is the main risk here.
- The denylist secret and the local file silently disagreeing.
- A workflow that runs untrusted PR code with secrets, or passes untrusted issue text
  through a shell (script injection).

## Approaches considered

- **A — one `pii-guard` command drives every layer (picked by Dave, 2026-12-21).** A
  small Python tool runs gitleaks (pattern rules from `.gitleaks.toml` plus an
  allowlist generated from `.pii-allowlist`), runs the denylist plus Luhn and
  ABA-routing checksum checks itself, and runs Presidio when asked (CI). Results come
  out in one redacted format. Pre-commit, CI and the issue scan all call it. Every list
  has one home. Cost: gitleaks is invoked as a binary by the wrapper rather than
  through gitleaks' published pre-commit hook.
- **B — the card's literal layout.** gitleaks' own pre-commit hook plus a separate
  Python denylist hook. Rejected: gitleaks can only match regexes (no checksum
  validation), so card numbers would be caught by shape alone (noisy), and the
  synthetic allowlist would live in two files (`.gitleaks.toml` and `.pii-allowlist`)
  that drift.
- **C — Presidio for everything** (it has deny-list recognizers). Rejected: the spaCy
  model download is too heavy for a pre-commit hook.

Decision on the denylist in CI (Dave, 2026-12-21): **store it as an Actions secret**
(`PII_DENYLIST`) so CI and the issue scan catch known names too, with a single source
of truth and a drift check (below).

Decision on gitleaks locally (Dave, 2026-12-06): contributors install it themselves
(`brew install gitleaks pre-commit`); the agent never installs tools.

## Design

### Where the code lives

`src/pii_guard/`: a second top-level package next to `ynab_mcp`. Because
`[tool.uv.build-backend] module-name = "ynab_mcp"`, it is **not** shipped in the
PyPI wheel (#86), but it is still covered by `pythonpath = ["src"]`, mypy (`files =
["src", "tests"]`), ruff/black and the coverage gate. Run it as
`uv run python -m pii_guard …`. (Builder: confirm the editable install exposes
`pii_guard`; if not, add a `[project.scripts]`-free path tweak, never ship it in the
wheel.)

Rough module split (the builder may adjust):

- `findings.py`: the `Finding` dataclass (path, line, rule id, layer, masked hint)
  and the one output formatter. No raw value ever leaves this module; a `Finding`
  doesn't store the matched text at all, only its span length.
- `allowlist.py`: parses `.pii-allowlist` (one entry per line, `#` comments; plain
  literals, plus optional `path:` glob entries for files that are wholly synthetic or
  are the guard's own config).
- `denylist.py`: parses the denylist (same line format), normalizes (case-folded,
  whitespace collapsed; entries that are all digits also match with spaces/dashes
  between digits), matches, and computes the **fingerprint** (SHA-256 of the
  normalized, sorted entries).
- `checksums.py`: Luhn (13–19 digit candidates) and ABA routing (9 digits, 3-7-1
  weighted checksum, valid first-two-digit range) validators, applied to digit-run
  candidates.
- `gitleaks_layer.py`: writes a temp gitleaks config that `[extend] path`s
  `.gitleaks.toml` and appends a global `[[allowlists]]` generated from
  `.pii-allowlist`, runs `gitleaks` with `--redact --no-banner` and JSON report
  output, and converts the report to `Finding`s. A missing binary is a hard failure
  with an install hint (`fail-hard-not-warn` rule), not a skip.
- `presidio_layer.py`: imported only when `--presidio` is passed; entities PERSON,
  PHONE_NUMBER, EMAIL_ADDRESS, LOCATION/address-like, US_BANK_NUMBER, CREDIT_CARD,
  with `allow_list` from `.pii-allowlist` and a score threshold. Applied to **text
  files only** (code and Markdown); the builder tunes the entity set and threshold
  against the whole repo until the baseline is clean without blanket path excludes.
- `cli.py` / `__main__.py`: the subcommands below.

### `.gitleaks.toml` (pattern rules, single home)

Extends gitleaks' default rules (so credentials are still caught) and adds:

- `pii-long-digit-run`: 10+ consecutive digits in fixtures (`tests/**`),
- `pii-account-context`: `account number`, `acct`, `acct #`, `account ending in`,
  `routing` followed by digits (masked forms like `xxxx1234` with real-looking tails
  included),
- `pii-card-shaped`: 13–19 digit groups with optional separators (the Python layer
  confirms Luhn; gitleaks catches the shape; the wrapper drops gitleaks card-shape
  findings the Luhn check rejects, so the net result is "Luhn-valid card numbers").

### Subcommands

- `pii-guard scan --staged`: the pre-commit entry. Scans the **staged** content of
  added/modified files (`git show :path`), so line numbers match what's being
  committed. Runs gitleaks + denylist (when `PII_DENYLIST_FILE` is set) + checksums,
  then the **drift check**.
- `pii-guard scan --diff <base>...<head> [--presidio]`: the CI entry. Scans files
  changed between two refs. Denylist comes from the `PII_DENYLIST` env var (the
  secret); if absent (fork PRs never get secrets) it prints one notice that the
  denylist layer was skipped and runs the rest.
- `pii-guard scan --text <file> [--presidio]`: the issue/PR entry; scans a text body
  read from a file (never from argv or a shell-interpolated string).
- `pii-guard denylist push`: the **only** sanctioned way to set the secret. Reads
  `PII_DENYLIST_FILE`, pipes it on stdin to `gh secret set PII_DENYLIST`, and sets repo
  variable `PII_DENYLIST_SHA256` to the fingerprint. Exposed as
  `make pii-denylist-push`.
- `pii-guard denylist check`: compares the local file's fingerprint to the repo
  variable (see drift check).

Exit codes: 0 clean, 1 findings, 2 a configuration/tooling error (missing gitleaks,
unreadable list, drift).

### Drift check (single source of truth for the denylist)

- Local → GitHub: on commit, when `PII_DENYLIST_FILE` is set, compare its fingerprint
  with the `PII_DENYLIST_SHA256` repo variable (read with `gh variable get`, cached in
  `.git/pii-guard/` for 24h so commits stay fast and mostly offline-safe). Mismatch →
  fail with "your denylist changed; run `make pii-denylist-push`". If the variable
  can't be read and there's no cache, fail with the reason and the escape hatch
  `PII_GUARD_SKIP_SYNC_CHECK=1` for that one commit. (Builder: this is a judgment call
  recorded below; fail vs. notice is Dave's to override.)
- GitHub side: the CI job computes the fingerprint of the `PII_DENYLIST` secret and
  fails if it doesn't match `PII_DENYLIST_SHA256`, which catches a secret edited by
  hand in the GitHub UI.
- Publishing a SHA-256 of the whole normalized list is safe: recovering it would mean
  guessing every entry exactly.

### Denylist location

Dave's list lives at `~/.config/ynab-mcp/pii-denylist.txt` (Dave creates and edits it;
agents never read it into chat or print its entries). `.env.example` documents
`PII_DENYLIST_FILE=~/.config/ynab-mcp/pii-denylist.txt`, and the tool expands `~`.
The day-one baseline and the live drift-check test run against it.

### Pre-commit

`.pre-commit-config.yaml` with one `repo: local` hook, `language: system`, entry
`uv run python -m pii_guard scan --staged`, `pass_filenames: false`. Setup is
`brew install gitleaks pre-commit` then `pre-commit install` (documented in
CONTRIBUTING and README). `make deps` doesn't install the hook automatically. Never
install tools or hooks behind the user's back.

### CI job

New job `pii` in `ci.yml` (on `pull_request` and `push` to `main`), so it can be a
required status:

- installs a **pinned** gitleaks release (download by version + SHA-256 checksum
  verification),
- `uv sync --group pii` (the new dependency group: `presidio-analyzer` and the spaCy
  model `en_core_web_lg` as a pinned wheel URL; uv cache keeps reruns fast),
- runs `pii-guard scan --diff <base>...<head> --presidio` with
  `PII_DENYLIST: ${{ secrets.PII_DENYLIST }}` passed via `env`,
- runs the secret-fingerprint check when the secret is present,
- runs the `pii`-marked tests (seeded Presidio + gitleaks tests).

Making `pii` a required status check on `main` is a repo-settings change; it goes
through `scripts/apply_repo_settings.py` / `.github/repo-settings/` if that is where
required checks live, and it's applied only with Dave's OK.

### Issue/PR text scan

New workflow `.github/workflows/pii-text-scan.yml`:

- Triggers: `issues` (opened, edited), `issue_comment` (created, edited),
  `pull_request_target` (opened, edited), `pull_request_review` (submitted, edited),
  `pull_request_review_comment` (created, edited). **Titles are scanned with the
  body.** Squash merges turn the PR title + body into the `main` commit message, so
  scanning them covers commit messages for merged work; no commit-msg hook. `pull_request_target` is used so fork PRs get the denylist secret and a
  token that can comment. It is safe because the job **checks out the base branch
  only** and never runs PR code; it scans only the body from the event payload.
- Skips events whose author is a bot (including its own comments) to avoid loops.
- Reads the title and body inside the script from `$GITHUB_EVENT_PATH` with `jq`
  and writes them to files. Never via `env:` (GitHub prints step env values in the
  public run log) and never `${{ }}`-interpolated into a script. Then it runs
  `pii-guard scan --text <file> --title <file> --presidio`. *(Amended 2026-12-21
  during build: the earlier "through `env`" wording leaked text into logs.)*
- On findings: adds label `possible-pii` and posts **one** comment (or updates its own
  earlier comment, found by a hidden marker) listing rule ids and a masked hint per
  finding, asking the author to edit the text, and @-mentioning the maintainer
  (`github.repository_owner`, overridable with a repo variable). It never edits the
  user's text. On a later clean edit it updates its comment to "resolved" and removes
  the label.
- Permissions: `issues: write`, `pull-requests: write`, `contents: read`.
- The `possible-pii` label is created by the workflow on first use if missing
  (idempotent `gh label create`). `.github/repo-settings/` has no label support today,
  and extending `apply_repo_settings.py` for one label is out of scope.
- Presidio runs here too, with the same `en_core_web_lg` model, restored from an
  Actions cache keyed on `uv.lock` so most events don't re-download it. Issue volume
  on this repo is low, so per-event cost is acceptable.

### `.pii-allowlist`

Checked in, seeded with what the baseline run turns up as synthetic: the test fixture
values (`xxxxxx4444`, `xxxxxx3333`, `Visa ...1234`, etc.), the copyright holder's name
in `LICENSE` (public by choice), well-known example values, and `path:` entries for
the guard's own config (`.gitleaks.toml`, `.pii-allowlist`). Every entry needs a short
`# why` comment.

### CONTRIBUTING.md (new)

- fixtures and examples must be synthetic (use the reserved test values: `4444`-style
  tails, `555-01xx` phones, `example.com` emails, Luhn-valid test card numbers from
  the card networks' published test ranges);
- how to run the hook (`brew install gitleaks pre-commit && pre-commit install`);
- how to add an allowlist entry (with a `# why`), and that adding a real value to it
  is never the fix;
- for maintainers: `PII_DENYLIST_FILE`, `make pii-denylist-push`, what the drift
  failure means.

### Seeded tests ("caught by each layer")

Realistic seed values are **generated at test time** (Luhn-valid card number from
random digits, ABA-valid routing number, a long account number, a person name
assembled from parts), so no realistic value is ever committed and the test file
itself passes the guard. Per layer:

- denylist + checksum layers: plain unit tests (`make tests`);
- gitleaks layer: runs the real binary on a temp file; marked `pii` and skipped
  with an explicit reason when `gitleaks` is not on PATH locally, and **required** in
  the CI `pii` job (the job fails if the binary is missing rather than skipping);
- Presidio layer: marked `pii`, run in the CI `pii` job;
- pre-commit entry: a temp git repo with a staged seeded file → `scan --staged`
  exits 1 and the output contains `file:line` + rule id and **not** the seed value;
- issue scan: `scan --text` on a seeded body plus the comment formatter (no raw
  value in the comment). The workflow wiring itself is verified live (test kit).

A shared assertion helper checks every layer's output never contains the seed value.

### Scope of a scan (whole file vs. new lines)

Every layer reads the **whole** staged/changed file (so Presidio's NER has context and
gitleaks sees multi-line matches), but **reports only findings on lines the change
adds** (staged diff for `--staged`; `base...head` diff for `--diff`). A PR that touches
an old file never fails on lines it didn't write. `--all` scans everything and reports
everything; it is used for the day-one baseline and is not wired to any hook.

### Notebooks

`.ipynb` files are parsed as JSON and scanned cell by cell, **outputs included**
(saved outputs from real input are the likeliest leak path for the
`write-teaching-notebook` kits). Findings report `path:cell N:line M`. No notebooks
exist yet, so this is covered by a seeded test only.

### Merge queue

`ci.yml` also runs on `merge_group`; the `pii` job does too (range
`merge_group.base_sha...merge_group.head_sha`; the secret is available there), so it
can be a required check without stalling the queue.

## Calls left to the builder

- Exact regexes, Presidio entity set and threshold, tuned until the whole-repo
  baseline is clean without blanket excludes.
- Module boundaries inside `src/pii_guard/`.
- gitleaks version pin and how the CI job downloads and verifies it.
- Whether masked hints show length only or length + last-character class.

## Judgment calls recorded here for review

- Drift check **fails** a commit when the repo variable can't be read and there's no
  cache (escape hatch per commit), rather than warning.
- `pull_request_target` for the PR-body scan (safe because no PR code is checked out).
- `en_core_web_lg` for accuracy (CI-only, cached) instead of the smaller models.
- `src/pii_guard/` as an unshipped sibling package instead of `scripts/` (the
  library-vs-scripts rule) or `src/ynab_mcp/` (would ship in the wheel).
- History is not scanned (non-goal), so nothing here cleans up older commits.
- Whole-file read, new-lines-only reporting (above).
- Notebook outputs are scanned (above).
- `possible-pii` label created on the fly rather than via repo-settings tooling.
