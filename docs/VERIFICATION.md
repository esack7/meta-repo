# Verification Status

This document records what the automated test suite verifies and what still requires manual or harness-based validation.

## Verified locally (`tests/run-tests.sh`)

- Shell syntax for all bundled helpers
- Skill `SKILL.md` frontmatter and `agents/openai.yaml` UI metadata presence
- Codex thin-wrapper resolution (`.agents/skills/*` → `.claude/skills/*`) with no duplicated helpers or templates
- Propio symlink resolution (`.propio/skills/*` → `.claude/skills/*`)
- Project-map constrained-layout parsing (positive and negative cases)
- Reference-clone setup, temporary-directory ownership, post-clone validation, refresh, and refusal paths
- Git 2.17 minimum-version enforcement
- Spec creation and guarded pre-prepare repository-selection amendment
- Preflight-first worktree preparation, dirty-worktree idempotence, and rollback behavior
- Atomic-preflight/stale-metadata behavior in `close-spec`
- Worktree registration under paths containing spaces
- `repos.txt` validation
- `.gitignore` behavior for ignored clone/worktree paths and trackable spec documents

Run:

```sh
tests/run-tests.sh
```

## Unverified (requires external harness)

The following items from `docs/PLAN.md` are **not** covered by static tests in this repository:

| Item | Status | Notes |
|------|--------|-------|
| Skill validator CLI | **Unverified** | `skill-validator` is not installed in this environment. Tests use frontmatter grep only. |
| Claude Code native discovery | **Unverified automatically** | Symlink readability is tested. Live `claude skills list` smoke tests are not run in `tests/run-tests.sh` (see manual checklist below). |
| Codex native discovery | **Unverified** | `$setup-repositories` and sibling invocations require an interactive Codex session. Wrapper structure and canonical targets are tested; live selector loading is not. |
| Propio native discovery | **Unverified** | `/skills` and `/skill setup-repositories` require an interactive Propio session. Symlink readability is tested; live selector loading is not. |
| Cursor native discovery | **Unverified** | `.cursor/commands/` and `.cursor/rules/` wrapper structure and canonical targets are tested; live command and rule loading requires an interactive Cursor session. |
| Natural-language skill routing | **Unverified** | Requires live agent sessions in each tool. |

### Manual smoke checklist

When validating in a fresh environment:

1. Open the meta-repo root in Claude Code and confirm all project skills appear in the skill selector.
2. Run a non-destructive invocation such as `/setup-repositories` with `repositories: []`.
3. Open the meta-repo in Codex and confirm the same skills appear via `.agents/skills` compatibility wrappers.
4. Run `$setup-repositories` with the empty project map.
5. Open the meta-repo in Propio, run `/skills`, and confirm the same skills appear via `.propio/skills` symlinks.
6. Run `/skill setup-repositories` with the empty project map.
7. Confirm Codex reads the canonical workflow linked by each wrapper and does not attempt to run a helper beneath `.agents/skills/`.
8. Open the meta-repo in Cursor and confirm `/link-local-packages` is offered as a command, and that the matching rule is available for agent-requested selection.

If any harness above is unavailable, treat that discovery path as unverified rather than equivalent to passing `tests/run-tests.sh`.

## Acceptance evidence

For each requirement, record the concrete check, the commit tested, and any limits
of the result. Update the evidence after changes to the tested inputs. An acceptance
review can use a small table like this example.

| Criterion | Result | Evidence | Limits |
|---|---|---|---|
| Interrupted operations preserve completed results | Verified | Commit `<full SHA>`, `tests/recovery.test.ts`, interrupted-operation fixture passed | Deterministic local fixture |
| Export opens in the supported desktop application | Pending | Manual check required | Automated file validation alone leaves this criterion pending |

Choose checks that exercise the requirement through its normal entry point. Include
relevant failure and recovery scenarios. Record remaining gaps explicitly before
requesting review or declaring a specification complete.

The GitHub Actions workflow runs the integration suite on Linux and macOS. Its
fixtures set their own Git identity and branch names for repeatable execution.

Delivery regression tests cover explicit enrollment, branch namespaces, dependencies,
read-only status, stale evidence, squash merges, rollback, early cleanup, and reopening.
Specs without delivery tracking also run through the existing lifecycle suite.

Package regression fixtures verify candidate tarball installation, failing checks,
report overwrite refusal, and an independent published dependency baseline. They
run against a local fixture server when npm is available.

Factory recovery tests interrupt real local processes during branch registration, implementation,
commit, and draft PR creation. They check worktree preservation, worker exclusion, and PR reuse
using local Git remotes and a simulated GitHub CLI. Run them with
`python3 tests/test-factory-recovery.py`.

Completion coverage includes remote spec branch ownership and interrupted creation,
slice PRs and dependent branches based on the integrated spec tip, multiple repositories,
unchanged default branches until human merge, final PR descriptions and human validation,
final PR reuse after response loss, CI failure and description-edit gates, unexpected
branch movement, non-`main` default branches, and cleanup after human squash merges
with source-branch deletion. These are deterministic local fixtures; live GitHub
branch protections and product workflow branch filters still need operator validation.

Review regressions also cover default-branch updates to open and merged final
PRs, fresh CI and description updates at the new tip, rejection of ordinary edits
and unrelated side-branch merges, preparation of newly planned repositories,
receipt metadata changes, default-targeted run warnings, and one GitHub PR
observation per verification snapshot.

Merge-content coverage rejects hidden edits in an otherwise clean default-branch
merge, attributes actual conflicting resolutions in open-PR handoffs and final
merge receipts (including source pruning), rejects merge-tree tool errors, and
confirms that fetching a repository invalidates its cached PR state.

Run `python3 tests/test-factory-spec.py` for the multi-repository pilot. It exercises
dependency ordering, exact PR-head and squash proof, offline npm candidate installation,
the published-package gate, and invalidation of stale acceptance evidence.
