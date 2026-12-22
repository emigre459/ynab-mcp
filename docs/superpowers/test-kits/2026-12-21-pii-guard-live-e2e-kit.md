# Live E2E kit: pii-guard (issue #83)

This kit checks every pii-guard layer against the real GitHub repo: the local
pre-commit hook, the CI `pii` job on a PR, and the `pii-text-scan` workflow on
issues. Run every command from the repo root, on macOS, with `gh` logged in as the
repo owner, in **one** terminal session (later steps reuse shell variables and
helper functions).

**Use only generated seed values. Never use real data.** Each seed comes from
`tests/pii_seeds.py`: a random, Luhn-valid card number outside the published
test ranges, built at run time. Nothing in this kit ever reads or prints your real
denylist file; you type its entries yourself in step 0.

**Timing.** Steps 0 and 1 work on any checkout that has pii-guard (the #83 branch
or `main` after merge). Steps 2 to 5 need the #83 PR merged first. Before merge,
`main` has no `pii` job to fail. Also, GitHub runs `issues` and
`pull_request_target` workflows from `main`'s copy of `pii-text-scan.yml`. Before
merge, the #83 stack PRs themselves already exercise the `pii` job on their own
diffs.

**Possible extra findings.** Where a step expects `checksum/card-luhn`, a
`presidio/credit_card` or a `gitleaks/pii-long-digit-run` line may also appear for
the same seed. Either is fine. The step passes if the expected line is there and
the seed value is not.

**Pass = every step shows its expected result.** Report back any step that doesn't,
with its output. Never paste a seed value into the report; the step numbers and
rule ids are enough.

## 0. Prerequisites

Install the tools, the hook and the PII dependency group:

```bash
brew install gitleaks pre-commit
uv sync --group pii
pre-commit install
```

Expected: `pre-commit installed at .git/hooks/pre-commit`.

Create the private denylist. Open it in your editor and type your real account
numbers, one per line. It lives outside the repo and is never committed:

```bash
mkdir -p ~/.config/ynab-mcp
touch ~/.config/ynab-mcp/pii-denylist.txt
chmod 600 ~/.config/ynab-mcp/pii-denylist.txt
open -e ~/.config/ynab-mcp/pii-denylist.txt
```

Then export the path (add this line to your shell profile too) and push the list
to the repo secret:

```bash
export PII_DENYLIST_FILE=~/.config/ynab-mcp/pii-denylist.txt
make pii-denylist-push
gh secret list --repo emigre459/ynab-mcp | grep PII_DENYLIST
gh variable list --repo emigre459/ynab-mcp | grep PII_DENYLIST_SHA256
uv run python -m pii_guard denylist check
```

Expected:

- `pushed PII_DENYLIST secret and PII_DENYLIST_SHA256 variable`
- a `PII_DENYLIST` secret row, and a `PII_DENYLIST_SHA256` variable row with a
  64-character hex value
- `denylist check` exits 0 and prints `denylist matches the GitHub secret`

## 1. A seeded commit is blocked locally

```bash
git switch -c pii-live-test-local
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
printf 'note: card %s\n' "$SEED" > pii-live-seed.txt
git add pii-live-seed.txt
git commit -m "test: pii-guard live seed" 2>&1 | tee /tmp/pii-hook.txt
grep -c "$SEED" /tmp/pii-hook.txt
```

Expected:

- The commit fails. The hook output reads `pii-guard (block personal financial
  data)...Failed`.
- It contains `pii-live-seed.txt:1 [checksum/card-luhn] (16 chars)`. A
  `presidio/credit_card` or `gitleaks/pii-long-digit-run` line may also appear.
- `grep -c` prints `0`: the seed value is not in the output.

Clean up the local test:

```bash
git restore --staged pii-live-seed.txt
rm pii-live-seed.txt /tmp/pii-hook.txt
git switch -
git branch -D pii-live-test-local
```

## Helpers for steps 2 to 5

Define these once, after the #83 PR has merged. `scan_wait` waits for a
`pii-text-scan` run newer than the one you noted, then watches it to the end.
`scan_log_leaks` counts the seed in that run's full log; it must always print `0`.

```bash
git switch main && git pull --ff-only
R=emigre459/ynab-mcp
latest_scan() { gh run list --repo "$R" --workflow pii-text-scan.yml --limit 1 --json databaseId --jq '.[0].databaseId // ""'; }
scan_wait() { while [ "$(latest_scan)" = "$1" ]; do sleep 3; done; gh run watch "$(latest_scan)" --repo "$R" --exit-status; }
scan_log_leaks() { gh run view "$(latest_scan)" --repo "$R" --log | grep -c -- "$SEED"; }
```

Expected: no output.

## 2. A seeded PR fails the `pii` job

`--no-verify` skips the local hook on purpose, so CI is the layer under test.

```bash
git switch -c pii-live-test-pr origin/main
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
printf 'note: card %s\n' "$SEED" > pii-live-seed.txt
git add pii-live-seed.txt
git commit --no-verify -m "test: pii-guard live seed (do not merge)"
git push -u origin pii-live-test-pr
gh pr create --draft --base main --title "pii-guard live test (do not merge)" --body "Seeded CI test for the pii job."
gh pr checks --watch
```

Expected: the `pii` check is `fail`. The other checks may pass.

Check the failure log names the file and rule but not the value:

```bash
RUN=$(gh run list --branch pii-live-test-pr --workflow ci.yml --limit 1 --json databaseId --jq '.[0].databaseId')
gh run view "$RUN" --log-failed > /tmp/pii-ci.txt
grep -c "pii-live-seed.txt:1 \[checksum/card-luhn\] (16 chars)" /tmp/pii-ci.txt
grep -c -- "$SEED" /tmp/pii-ci.txt
```

Expected: the first `grep -c` prints `1` or more; the second prints `0`. A
`presidio/credit_card` or `gitleaks/pii-long-digit-run` line may also be in the log.

Opening the PR also triggered `pii-text-scan` on its title and body. They are
clean, so that run posts nothing. Close the PR and delete the branch (this is
cleanup, not a merge):

```bash
gh pr close pii-live-test-pr --delete-branch
git switch main
git branch -D pii-live-test-pr
rm -f /tmp/pii-ci.txt
```

## 3. A seeded issue gets the label, the comment and the mention

```bash
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
B=$(latest_scan)
URL=$(gh issue create --repo "$R" --title "pii-guard live test (delete me)" --body "line one
card $SEED")
N=${URL##*/}
scan_wait "$B"
scan_log_leaks
gh issue view "$N" --repo "$R" --json labels --jq '.labels[].name'
gh api "repos/$R/issues/$N/comments" --jq '.[].body' > /tmp/pii-comment.txt
cat /tmp/pii-comment.txt
grep -c -- "$SEED" /tmp/pii-comment.txt
```

Expected:

- `gh run watch` ends with the run `completed` / `success`.
- `scan_log_leaks` prints `0`: the seeded body is nowhere in the public run log.
  The workflow reads the text from the event payload file, never through `env:`.
- The label list contains `possible-pii`.
- There is exactly one comment, from `github-actions`. It starts with the hidden
  marker `<!-- pii-guard -->` and mentions the repo owner (`@emigre459`), or
  `PII_NOTIFY` if that repo variable is set.
- It has the bullet `` - `body` / line 2: checksum/card-luhn (16 chars) ``. Line 2
  matches the seed's line in the body. A `presidio/credit_card` or
  `gitleaks/pii-long-digit-run` bullet may also appear.
- It asks the author to edit the text.
- The final `grep -c` prints `0`: the comment does not contain the value.
- GitHub sends you a notification for the mention
  (https://github.com/notifications).

## 4. Editing the issue clean resolves it

```bash
B=$(latest_scan)
gh issue edit "$N" --repo "$R" --body "line one
card removed"
scan_wait "$B"
scan_log_leaks
gh issue view "$N" --repo "$R" --json labels --jq '.labels[].name'
gh api "repos/$R/issues/$N/comments" --jq '.[].body'
```

Expected:

- The run is `success`, and `scan_log_leaks` prints `0`.
- `possible-pii` is gone from the label list.
- There is still exactly one comment, now edited to
  ``Resolved: pii-guard no longer finds personal data in `body`.`` No new comment
  was added.
- Your issue text is exactly what you set; the workflow never edits it.

## 5. Title-only and comment variants

A seeded title with an empty body is scanned as the title alone:

```bash
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
B=$(latest_scan)
URL2=$(gh issue create --repo "$R" --title "card $SEED" --body "")
N2=${URL2##*/}
scan_wait "$B"
scan_log_leaks
gh api "repos/$R/issues/$N2/comments" --jq '.[].body' | grep -F -- '- `title` / line 1: checksum/card-luhn (16 chars)'
B=$(latest_scan)
gh issue edit "$N2" --repo "$R" --title "pii-guard live test 2 (delete me)"
scan_wait "$B"
gh issue view "$N2" --repo "$R" --json labels --jq '.labels[].name'
```

Expected: `scan_log_leaks` prints `0`, and `grep` prints the `title` bullet. After
the title edit, the label list no longer contains `possible-pii`.

A seeded comment gets its own report, which is resolved separately:

```bash
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
B=$(latest_scan)
gh issue comment "$N" --repo "$R" --body "card $SEED"
scan_wait "$B"
scan_log_leaks
gh issue view "$N" --repo "$R" --json labels --jq '.labels[].name'
gh api "repos/$R/issues/$N/comments" --jq '.[].body' | grep -c -- "$SEED"
B=$(latest_scan)
gh issue comment "$N" --repo "$R" --edit-last --body "card removed"
scan_wait "$B"
gh issue view "$N" --repo "$R" --json labels --jq '.labels[].name'
```

Expected:

- `scan_log_leaks` prints `0`.
- After the seeded comment, the label list contains `possible-pii`.
- A second pii-guard comment appears. It names `` `comment-<id>` `` and lists
  `` - `body` / line 1: checksum/card-luhn (16 chars) `` (line 1 of that comment's
  text). The first, resolved comment is unchanged.
- The second `grep -c` prints `1`: only your own comment holds the seed, never the
  bot's.
- After the edit, the second pii-guard comment reads resolved and `possible-pii` is
  gone.

**Deleted, not edited.** The workflow runs on create and edit, not on delete. If
someone deletes a seeded comment instead of editing it, its pii-guard report stays
open and `possible-pii` stays on the thread. Clear them by hand, with `CID` set to
the deleted comment's id (from its pii-guard report's `comment-<id>`):

```bash
CID=123456789
BOT=$(gh api "repos/$R/issues/$N/comments" --paginate --jq ".[] | select(.body | contains(\"pii-guard:source=comment-$CID \")) | .id")
gh api --method DELETE "repos/$R/issues/comments/$BOT"
gh issue edit "$N" --repo "$R" --remove-label possible-pii
```

Only remove the label if no other pii-guard report on the thread is still open.

## 6. Fork PR notes (read; optional to run)

- **CI `pii` job on a fork PR.** Fork PRs get no repo secrets, so the scan prints
  `notice: PII_DENYLIST not set; denylist layer skipped` once. The other layers
  (gitleaks, checksum, Presidio) still run and can fail the job. The fingerprint
  step prints `PII_DENYLIST secret not available; skipping fingerprint check.`
- **`pii-text-scan` on a fork PR.** The workflow uses `pull_request_target`, so it
  runs from `main`'s workflow file with the denylist secret and a token that can
  comment. It checks out the base branch only (no `ref`), never the fork's code. It
  reads only the PR title and body from the event payload file.
- To run it for real you need a second GitHub account. Fork the repo, open a PR
  whose body holds a seed, then confirm steps 3 and 4 behave the same on the PR.

## 7. Cleanup

Deleting the test issues also removes their edit history, which still holds the
seeds. Synthetic seeds are harmless, but delete them anyway:

```bash
gh issue delete "$N" --repo "$R" --yes
gh issue delete "$N2" --repo "$R" --yes
rm -f /tmp/pii-comment.txt
unset SEED URL URL2 N N2 B CID BOT RUN
git status --short
```

Expected: both deletes succeed and `git status --short` is empty. Keep the
`possible-pii` label; the workflow reuses it.

If a **real** value ever lands in an issue or PR, also open the issue's edit
history ("edited" menu, then the revision, then "Delete revision from history").
Deleting the revision removes the old text.
