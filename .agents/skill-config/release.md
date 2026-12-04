<!-- .agents/skill-config/release.md: ynab-mcp's notes for the vendored `release` skill -->

## This repo does not publish releases yet

ynab-mcp has no `release-drafter.yml` / `release.yml` workflow and no published
releases. Before Step 0, check `.github/workflows/`: if `release-drafter.yml` is
absent, tell the user the repo has no release infrastructure yet and **stop** — do
not offer or publish a `v0.0.0` baseline, and do not run `gh workflow run`.

Remove this file once a card adds the release workflows (copied from
`emigre459/agentic-ai-dev-template` at the pinned release).
