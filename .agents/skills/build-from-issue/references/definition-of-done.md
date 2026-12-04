# Definition-of-done cards: verify the epic, then close it

A **definition-of-done (DoD) card** is the card that checks an epic's End-state and
closes the epic (`clean-up-kanban` §1b). Every sibling blocks it and it blocks the
epic, so it enters the ready set once its siblings close (§7 ignores an epic's
blockers that are its own sub-issues). Building one is verification, not code: this
file replaces Steps 1a–12 of `SKILL.md` when the target is a DoD card. It also holds
the rule for any card `build-from-issue` files under an epic (the last section).

## Contents

- When it applies · Verify the End-state · Everything shown · A gap
- At the cap · Successor epic · After · Filing cards under an epic

## When it applies

The target issue (Step 1) carries the `definition-of-done` label.

- **Skipped:** Steps 1a–1e, 2b, 3–6, 7, 8, 9, 11 and 12. Nothing is committed, so no
  branch is created, renamed or linked (leave the current branch as it is), and a DoD
  card gets no PR. The End-state check and the user's OK below replace Steps 7 and 8.
- **Not ready yet** (check first, before claiming anything): the DoD card is ready
  only when every other sub-issue of its epic is closed. Check both the DoD card's
  open GH-native blockers and the epic's open sub-issues
  (`gh api repos/<owner>/<repo>/issues/<epic>/sub_issues --paginate`), since a child
  nested by hand may not be wired to block the DoD card. If any is still open, stop:
  list them, offer them as picks instead (Step 0's ranking), and offer to wire any
  open child that is not wired yet (the filing rule below, steps 2–3). Verify only if
  the user says to check early anyway, and then close nothing.
- **Run:** Step 1f items 1–2 only (find and read the epic, its amendments and its
  children: the epic is the whole subject). Skip its items 3–4: closed blockers and a
  reached End-state are what a DoD card expects to find, not staleness, and the check
  below replaces that gate. Then Step 1g (claim the card and the epic; with no branch,
  the assignee is the only sign the card is taken), and a short Step 2 read-back that
  lists the End-state items you will check.

## Verify the End-state

1. Re-read the epic body: its `## End-state`, plus any `## Amendment` block that
   changes it, and the DoD card's own acceptance bullets.
2. `git fetch origin`, then check each End-state item on `origin/main`: read the
   files (`git show origin/main:<path>`), grep for the mechanism and its call sites,
   and find the merged PRs that closed the siblings
   (`gh issue view <n> --json closedByPullRequestsReferences`). A sibling closed as
   not planned is checked against the items it was meant to deliver.
3. Present a table, one row per item: the item quoted, `✅ shown on main` or
   `❌ gap`, and evidence a reviewer can follow (`file:line`, PR number, test name).
4. An item only the user can prove live (a deploy, credentials, a paid service) gets
   a handoff like Step 7b's, given in chat only: exact steps and what passing looks
   like; nothing is committed (no kit file, notebook or `explain-diff-merge-review`).
   Wait for the result; a failed live check becomes a `❌ gap` row.

## Everything shown

Every row is ✅. Ask the user, in a short `AskUserQuestion`, whether to close; only
the user's OK this session closes anything. Then:

1. Comment the audit table on the DoD card and close it, then close the epic with a
   comment linking the merged PRs (one line each: PR, sibling, what it delivered).
2. Read back both states (`gh issue view <n> --json state`).

## A gap

Any ❌ row. Each gap becomes a new card with Why and Acceptance bullets, drafted for
the user's approval, then filed under the epic by the filing rule below, so it
blocks the DoD card. The DoD card stays open, with a comment holding the audit table
and links to the gap cards. There is no PR on the DoD card: each gap card is built
later through the normal path.

Once every gap card closes, the DoD card is ready again (Step 0 / Step 11b propose
it). The next run checks the whole End-state again, not only the gaps, because a
later merge can break an item that passed before.

## At the cap

Gap cards follow the epic child cap like any child (`clean-up-kanban` §1a), so an
epic at its cap can't take them. Give the user both ways out, with a recommendation:

- **One gap card:** a one-off override recorded in the epic body as
  `Child cap override — YYYY-MM-DD: <N> (<reason>)`, where `<N>` is the epic's
  current count plus one (not the cap plus one: a lowered cap can leave an epic over
  it already), keeping the gap under this epic. A successor epic isn't offered: it
  would hold a single card, and `plan-issues` creates a one-card epic only on the
  user's explicit insistence (its would-be-epic escape hatch). The override works
  only below GitHub's ceiling of 51 children (§1a). At 51, use the escape hatch:
  file the gap card unparented with `Would-be epic: <title>` in its body (the
  `clean-up-kanban` §4 sweep nests it once a second card joins), record the moved
  End-state item in a dated amendment block on this epic, and, with the user's OK,
  close the DoD card and then the epic, each comment naming the gap card.
- **two or more gap cards:** recommend a successor epic (next section); the override
  stays on offer.

## Successor epic

Used for two or more gap cards, when the epic is at its cap (above) or the user
decides the remaining End-state belongs to a later push. With one gap card the gap
stays under this epic (with the override above when at the cap), since a one-card
successor epic is only a would-be epic (above).

1. Create the successor epic and its gap cards through `/plan-issues`: its
   `## Foundation` names this epic, and it gets its own DoD card.
2. Wire the successor epic as blocked by this epic (dependent = the successor,
   blocker = this epic's database ID; `clean-up-kanban` §3 epic ordering), and read
   the edge back.
3. Append a dated amendment block to this epic's body recording which End-state
   items moved to the successor.
4. With the user's OK, close the DoD card, then close the epic, each with a comment
   naming the successor epic and the moved items.

## After

No PR exists, so run Step 11b item 1 (propose the next card) on the board as it now
stands, not as-if-merged. Item 3's re-sync applies to any card this run filed.

## Filing cards under an epic

Applies whenever `build-from-issue` files or re-homes a card under an epic: Step 11b
item 3's follow-on cards and re-homes, and the gap cards above.

1. **Cap check.** The cap is the newest `Child cap override — …` line in the epic
   body; without one, `max-epic-children` from the shared
   `.agents/skill-config/kanban.md`; without that, default 20 (`clean-up-kanban`
   §1a, which also sets GitHub's ceiling of 51). The count is
   `gh api repos/<owner>/<repo>/issues/<epic> --jq .sub_issues_summary.total` plus
   the cards being nested. Over the cap with two or more cards, offer a successor
   epic or the user's one-off override; with one card, only the override (as in
   "At the cap", including the escape hatch at 51). Record an override in the epic
   body before nesting.
2. **Nest.** A re-homed card first leaves its old epic: read its actual parent and
   un-nest it (`clean-up-kanban` §3 Re-parents). Then nest it under this epic,
   `gh api -X POST repos/<owner>/<repo>/issues/<epic>/sub_issues -F sub_issue_id=<card-db-id>`,
   and read the epic's `sub_issues` back.
3. **Find the DoD card:** the epic's open sub-issue labeled `definition-of-done` (the
   `plan-issues` Phase 2 DoD lookup prints its number and database ID). **No open DoD
   card:** offer to create one (`clean-up-kanban` §1b) and create it only with the
   user's OK. It is blocked by every open sibling, and the DoD → epic edge is wired
   only if that edge is missing (GitHub refuses a duplicate).
4. **Wire** each new or re-homed card to block it, as `plan-issues` Phase 5 "DoD
   edges" does (dependent = the DoD card, blocker = the card's database ID), and read
   each edge back. A re-homed card first drops its edge to the old epic's DoD card,
   or that card stays blocked by work that is no longer its epic's. Read the old DoD
   card's blockers,
   `gh api repos/<owner>/<repo>/issues/<old-dod>/dependencies/blocked_by --paginate --jq '.[].id'`.
   Only if the card's ID is listed, drop the edge with
   `gh api -X DELETE repos/<owner>/<repo>/issues/<old-dod>/dependencies/blocked_by/<card-db-id>`
   (unlinking, not deleting an issue). The edge may already be gone: a hand-nested
   card may never have been wired, or the re-parent in step 2 dropped it. GitHub
   refuses to delete a missing edge.
