---
name: factory
description: Build and review spec slices with Claude Code or Codex, resume interrupted work, hand off authorized ready or draft PRs, and verify multi-repository delivery.
---

Run the shared command from the meta-repo root. The factory requires delivery
tracking: if the spec has no `delivery.json`, initialize it with `spec-status ... init`
and plan its slices first. Repositories without `repo_checks` in
`factory/config.json` are reported as blockers; ask the user for their checks
rather than guessing. For previews, use
`bin/factory plan <spec> [--slice <slice>] [--profile <profile>]`.
For authorized implementation, use
`bin/factory run <spec> --slice <slice> [--profile <profile>]`.
For an interrupted slice, use `bin/factory status <spec>` and
`bin/factory resume <spec> [--slice <slice>]`. Select the handoff from the user's working agreement. When it calls for a PR
ready for review, use `--ready-pr` on run or resume. This includes promoting an
existing factory draft after CI and posting the automated reviewer’s rationale on the PR. Choose `--draft-pr` for an explicitly draft
handoff. Resume remembers the selected mode.
Use `--local-only` if the user narrows the handoff to local work.
The built-in profiles are `mixed`, `claude`, and `codex`.

For spec-wide implementation, run `bin/factory run <spec> [--profile <profile>]`
after preparation and after each merge. Use `bin/factory verify <spec> [--json]`
to reconcile current merges, package compatibility and acceptance across the
spec. Report any blocked dependency and the outstanding action.

For specs intended for completion mode, start with `complete` before the first
slice. Without an integration record, `plan`/`run` warn that their slices target
the default branch and cannot later be adopted by completion mode.

When the user authorizes completing one named spec,
run `bin/factory complete <spec> [--profile <profile>]`. Rerun the same
command after an interruption. It creates remote `spec/<spec>/main` branches,
targets slice PRs and dependency proofs there, and merges reviewed slices only
into those branches. After integrated acceptance and CI pass in every repository,
it opens final PRs to the configured default branches with the spec and human
validation instructions. Report that handoff and leave the final PRs for human
review and merge. Completion never merges those final PRs. Worktrees remain until
the human merges are confirmed and default-branch CI passes on a later rerun.
CI workflows must accept slice PRs targeting `spec/**` and run on the integrated
spec tips. Existing default-targeted runs require explicit migration; do not
retarget their PRs or rewrite merge evidence automatically.
Report a required review, release, scope change, or other blocker to the user.

Use the preview to explain missing prerequisites. Preserve the working
agreement and report the command's handoff, evidence, and any blocker.
When `--ready-pr` returns, apply the
[PR description guidance](../../../docs/software-factory.md#write-the-description-for-the-pr-reader)
and verify any CI run triggered by the edit before reporting the handoff.
See [factory setup and checks](../../../docs/software-factory.md).
