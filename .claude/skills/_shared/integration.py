"""Create and validate spec integration refs without changing reference worktrees."""

from copy import deepcopy

from delivery import AwaitingMerge, atomic_json, git, is_ancestor


def check_tip(d, repo, head, data=None):
    data = d.load() if data is None else data
    receipt = data["integration"]["repositories"][repo]
    ref, _ = d.paths(repo)
    if not is_ancestor(ref, receipt["base_commit"], head):
        raise ValueError(f"{repo}: spec branch diverged from its recorded starting commit")
    allowed = {receipt["base_commit"]}
    for s in data["slices"]:
        if s["repo"] == repo and s.get("pr"):
            p = d.pr_state(s, allow_open_head=True)
            if p["state"] == "MERGED" and p.get("mergeCommit"):
                allowed.add(p["mergeCommit"]["oid"])
    if head not in allowed:
        if receipt.get("head") and receipt.get("pr"):
            try:
                proof = d.confirm_integration(repo, data)
            except AwaitingMerge:
                d.check_default_merges(repo, receipt["head"], head, pr=receipt["pr"])
                return
            if proof["head"] == head:
                return
        raise ValueError(f"{repo}: spec branch has an unrecorded head; inspect it before continuing")


def prepare(d):
    data = d.load()
    d.reset_observations()
    branch = f"spec/{d.spec}/main"
    repos = sorted({s["repo"] for s in data["slices"]})
    if not repos or not data["working_agreement"].strip():
        raise ValueError("populate the slice plan and working agreement before preparing spec integration")
    recorded = data.get("integration", {}).get("repositories", {})
    if any((s.get("branch") or s.get("pr")) and s["repo"] not in recorded for s in data["slices"]):
        raise ValueError("this spec already started against the default branch; explicit migration is required before factory complete")
    remote_ref = "refs/heads/" + branch
    observed, bases = {}, {}
    # Validate every repository before recording intent or creating a remote ref.
    for repo in repos:
        ref, _ = d.paths(repo)
        if branch == d.repos[repo]["default"]:
            raise ValueError("spec branch collides with the configured default branch")
        if git(ref, "remote", "get-url", "--push", "--all", "origin").splitlines() != [d.repos[repo]["url"]]:
            raise ValueError(f"{repo}: origin push destination differs from the selected repository")
        default = d.repos[repo]["default"]
        git(ref, "fetch", "--no-tags", "origin", f"+refs/heads/{default}:refs/remotes/origin/{default}")
        bases[repo] = git(ref, "rev-parse", "refs/remotes/origin/" + default)
        remote = git(ref, "ls-remote", "--heads", "origin", remote_ref)
        observed[repo] = remote.split()[0] if remote else None
        if repo not in recorded and remote:
            raise ValueError(f"{repo}: remote spec branch already exists without an ownership record; refusing to adopt it")
        if repo in recorded:
            if remote:
                git(ref, "fetch", "--no-tags", "origin", f"+{remote_ref}:refs/remotes/origin/{branch}")
                check_tip(d, repo, git(ref, "rev-parse", "refs/remotes/origin/" + branch), data)
            elif recorded[repo].get("pr"):
                d.confirm_integration(repo, data)
            elif any(s["repo"] == repo and s.get("branch") for s in data["slices"]):
                raise ValueError(f"{repo}: active spec branch disappeared; refusing to recreate it")
    if set(recorded) != set(repos):
        updated = deepcopy(data)
        updated["integration"] = dict(branch=branch, repositories={
            r: recorded[r] if r in recorded else dict(base_commit=bases[r]) for r in repos})
        d.validate(updated)
        atomic_json(d.path, updated)
        data = updated
    for repo in repos:
        ref, _ = d.paths(repo)
        receipt = data["integration"]["repositories"][repo]
        if observed[repo] is None:
            if receipt.get("pr"):
                d.confirm_integration(repo, data)
                continue  # GitHub may delete the final PR's source branch after human merge.
            # Persisted intent plus a create-only lease makes interrupted creation retryable.
            git(ref, "push", "--no-follow-tags", "--recurse-submodules=no",
                f"--force-with-lease={remote_ref}:", "origin", f"{receipt['base_commit']}:{remote_ref}")
        git(ref, "fetch", "--no-tags", "origin", f"+{remote_ref}:refs/remotes/origin/{branch}")
        check_tip(d, repo, git(ref, "rev-parse", "refs/remotes/origin/" + branch), data)
        print(f"Spec branch ready: {repo}/{branch}", flush=True)
