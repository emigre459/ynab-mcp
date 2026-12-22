# Live E2E kit: pii-guard (issue #83)

This kit checks every pii-guard layer against the real GitHub repo: the local
pre-commit hook, the CI `pii` job on a PR, and the `pii-text-scan` workflow on
issues. Run every command from the repo root, on macOS, with `gh` logged in as the
repo owner.

**Use only generated seed values. Never use real data.** Each seed comes from
`tests/pii_seeds.py`: a random, Luhn-valid card number outside the published
test ranges, built at run time. Nothing in this kit ever reads or prints your real
denylist file; you type its entries yourself in step 0.

**Timing.** Steps 0 to 2 work on the PR branch. Steps 3 to 6 need the PR merged
first: GitHub runs `issues` and `pull_request_target` workflows from `main`'s copy
of `pii-text-scan.yml`.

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
  `presidio/credit_card` line may also appear.
- `grep -c` prints `0`: the seed value is not in the output.

Clean up the local test:

```bash
git restore --staged pii-live-seed.txt
rm pii-live-seed.txt /tmp/pii-hook.txt
git switch -
git branch -D pii-live-test-local
```

## 2. A seeded PR fails the `pii` job

`--no-verify` skips the local hook on purpose, so CI is the layer under test.

```bash
git switch -c pii-live-test-pr origin/main
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
printf 'note: card %s\n' "$SEED" > pii-live-seed.txt
git add pii-live-seed.txt
git commit --no-verify -m "test: pii-guard live seed (do not merge)"
git push -u origin pii-live-test-pr
gh pr create --draft --title "pii-guard live test (do not merge)" --body "Seeded CI test for the pii job."
gh pr checks --watch
```

Expected: the `pii` check is `fail`. The other checks may pass.

Check the failure log names the file and rule but not the value:

```bash
RUN=$(gh run list --branch pii-live-test-pr --workflow ci.yml --limit 1 --json databaseId --jq '.[0].databaseId')
gh run view "$RUN" --log-failed > /tmp/pii-ci.txt
grep -c "pii-live-seed.txt:1 \[checksum/card-luhn\] (16 chars)" /tmp/pii-ci.txt
grep -c "$SEED" /tmp/pii-ci.txt
```

Expected: the first `grep -c` prints `1` or more; the second prints `0`.

Close the PR and delete the branch (this is cleanup, not a merge):

```bash
gh pr close pii-live-test-pr --delete-branch
git switch main
git branch -D pii-live-test-pr
rm -f /tmp/pii-ci.txt
```

## 3. A seeded issue gets the label, the comment and the mention

After the #83 PR merges:

```bash
git switch main && git pull --ff-only
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
URL=$(gh issue create --repo emigre459/ynab-mcp --title "pii-guard live test (delete me)" --body "line one
card $SEED")
N=${URL##*/}
echo "$N"
sleep 20
gh run list --repo emigre459/ynab-mcp --workflow pii-text-scan.yml --limit 1
```

Expected: the latest `pii-text-scan` run for event `issues` is `completed` /
`success`. If it is still running, wait and re-run the `gh run list` line.

```bash
gh issue view "$N" --repo emigre459/ynab-mcp --json labels --jq '.labels[].name'
gh api "repos/emigre459/ynab-mcp/issues/$N/comments" --jq '.[].body' > /tmp/pii-comment.txt
cat /tmp/pii-comment.txt
grep -c "$SEED" /tmp/pii-comment.txt
```

Expected:

- The label list contains `possible-pii`.
- There is exactly one comment, from `github-actions`. It starts with the hidden
  marker `<!-- pii-guard -->` and mentions the repo owner (`@emigre459`), or
  `PII_NOTIFY` if that repo variable is set.
- It has the bullet `` - `body` / line 2: checksum/card-luhn (16 chars) ``. Line 2
  matches the seed's line in the body. A `presidio/credit_card` bullet may also
  appear.
- It asks the author to edit the text.
- `grep -c` prints `0`: the comment does not contain the value.
- GitHub sends you a notification for the mention
  (https://github.com/notifications).

## 4. Editing the issue clean resolves it

```bash
gh issue edit "$N" --repo emigre459/ynab-mcp --body "line one
card removed"
sleep 20
gh run list --repo emigre459/ynab-mcp --workflow pii-text-scan.yml --limit 1
gh issue view "$N" --repo emigre459/ynab-mcp --json labels --jq '.labels[].name'
gh api "repos/emigre459/ynab-mcp/issues/$N/comments" --jq '.[].body'
```

Expected:

- The run is `success`.
- `possible-pii` is gone from the label list.
- There is still exactly one comment, now edited to
  ``Resolved: pii-guard no longer finds personal data in `body`.`` No new comment
  was added.
- Your issue text is exactly what you set; the workflow never edits it.

## 5. Title-only and comment variants

A seeded title with an empty body is scanned as the title alone:

```bash
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
URL2=$(gh issue create --repo emigre459/ynab-mcp --title "card $SEED" --body "")
N2=${URL2##*/}
sleep 20
gh api "repos/emigre459/ynab-mcp/issues/$N2/comments" --jq '.[].body' | grep -F -- '- `title` / line 1: checksum/card-luhn (16 chars)'
gh issue edit "$N2" --repo emigre459/ynab-mcp --title "pii-guard live test 2 (delete me)"
sleep 20
gh issue view "$N2" --repo emigre459/ynab-mcp --json labels --jq '.labels[].name'
```

Expected: `grep` prints the `title` bullet. After the title edit, the label list
no longer contains `possible-pii`.

A seeded comment gets its own report, which is resolved separately:

```bash
SEED=$(PYTHONPATH=tests uv run python -c "import pii_seeds as s; print(s.card_number())")
gh issue comment "$N" --repo emigre459/ynab-mcp --body "card $SEED"
sleep 20
gh issue view "$N" --repo emigre459/ynab-mcp --json labels --jq '.labels[].name'
gh api "repos/emigre459/ynab-mcp/issues/$N/comments" --jq '.[].body' | grep -c "$SEED"
gh issue comment "$N" --repo emigre459/ynab-mcp --edit-last --body "card removed"
sleep 20
gh issue view "$N" --repo emigre459/ynab-mcp --json labels --jq '.labels[].name'
```

Expected:

- After the seeded comment, the label list contains `possible-pii`.
- A second pii-guard comment appears. It names `` `comment-<id>` `` and lists
  `` - `body` / line 1: checksum/card-luhn (16 chars) `` (line 1 of that comment's
  text). The first, resolved comment is unchanged.
- `grep -c` prints `1`: only your own comment holds the seed, never the bot's.
- After the edit, the second pii-guard comment reads resolved and `possible-pii` is
  gone.

## 6. Fork PR notes (read; optional to run)

- **CI `pii` job on a fork PR.** Fork PRs get no repo secrets, so the scan prints
  `notice: PII_DENYLIST not set; denylist layer skipped` once. The other layers
  (gitleaks, checksum, Presidio) still run and can fail the job. The fingerprint
  step prints `PII_DENYLIST secret not available; skipping fingerprint check.`
- **`pii-text-scan` on a fork PR.** The workflow uses `pull_request_target`, so it
  runs from `main`'s workflow file with the denylist secret and a token that can
  comment. It checks out the base branch only (no `ref`), never the fork's code. It
  scans only the PR title and body from the event payload.
- To run it for real you need a second GitHub account. Fork the repo, open a PR
  whose body holds a seed, then confirm steps 3 and 4 behave the same on the PR.

## 7. Cleanup

Deleting the test issues also removes their edit history, which still holds the
seeds. Synthetic seeds are harmless, but delete them anyway:

```bash
gh issue delete "$N" --repo emigre459/ynab-mcp --yes
gh issue delete "$N2" --repo emigre459/ynab-mcp --yes
rm -f /tmp/pii-comment.txt
unset SEED URL URL2 N N2
git status --short
```

Expected: both deletes succeed and `git status --short` is empty. Keep the
`possible-pii` label; the workflow reuses it.

If a **real** value ever lands in an issue or PR, also open the issue's edit
history ("edited" menu, then the revision, then "Delete revision from history").
Deleting the revision removes the old text.
