"""Hand integrated specs to a human; final PRs are never merged by the factory."""

import json
import shlex
import tempfile
import time
from urllib.parse import urlsplit

from agents import FactoryError
from completion import (BODY_LIMIT, PR_STATE, check_workflows, graphql,
                        verify_main_builds, wait_for, workflow_runs)
from delivery import AwaitingMerge, atomic_json, exclusive, git, run
from drafts import lookup, neutralize_markdown, pending_checks, verify_pr

START = "<!-- factory-spec -->"
END = "<!-- /factory-spec -->"


def save_receipt(d, repo, expected, **fields):
    with exclusive(d.directory):
        data = d.load()
        if data != expected:
            raise FactoryError("delivery record changed during the final PR handoff; rerun factory complete")
        data["integration"]["repositories"][repo].update(fields)
        d.validate(data)
        atomic_json(d.path, data)
        return data


def spec_description(d, data, repo, head, build, config, human_resolutions=()):
    default = d.repos[repo]["default"]
    branch = data["integration"]["branch"]
    requirements = (d.directory / "requirements.md").read_text().strip()
    checks = config["repo_checks"].get(repo)
    if checks is None:
        raise FactoryError(f"configure repo_checks for {repo} before the final PR handoff")
    commands = list(checks)
    slices = [s for s in data["slices"] if s["repo"] == repo]
    for s in slices:
        for criterion in s["criteria"]:
            for argv in s.get("factory_checks", {}).get(criterion, []):
                if argv not in commands:
                    commands.append(argv)
    section = [START, f"## Spec: {d.spec}", "", requirements, "", "## Integrated slices", ""]
    for s in slices:
        section.append(f"- `{s['id']}`: PR #{s['pr']}, reviewed `{s['merge_evidence']['head']}`, "
                       f"integrated `{s['merge_evidence']['commit']}`.")
    peers = [f"`{name}`" for name in data["integration"]["repositories"] if name != repo]
    if peers:
        section.extend(["", "Coordinated repositories: " + ", ".join(peers) +
                        ". Review their final spec PRs and any package release requirements before merging."])
    section.extend(["", "## Verification", "", f"Integrated commit: `{head}`", "",
                    f"[Integrated branch CI]({build['url']}) passed at this exact commit."])
    if human_resolutions:
        section.extend(["", "### Human-reviewed conflict resolutions", "",
                        "The following merge commits resolved conflicts. Their full contents require human "
                        "review; the factory does not certify them as preserving the earlier reviewed content.", ""])
        section.extend(f"- `{commit}`" for commit in human_resolutions)
    section.extend(["",
                    "## Human validation before merging", "",
                    f"1. Fetch and check out `{branch}` at `{head}` in a disposable checkout:", "",
                    "```sh", f"git fetch origin {branch}", f"git switch --detach {head}", "```", "",
                    "2. Install the repository's documented development dependencies and run these checks from its root:", "",
                    "```sh", *map(shlex.join, commands), "```", "",
                    "3. Exercise the acceptance criteria below and compare the observable behavior with the spec. "
                    "Review the complete diff, slice reviews, and package receipts; automated tests alone do not replace this review.", ""])
    section.extend(f"- {text}" for text in data["criteria"].values())
    validation = d.directory / "validation.md"
    if validation.is_file():
        section.extend(["", "### Spec validation procedure", "", validation.read_text().strip()])
    section.extend(["", f"4. Confirm this PR's CI is green at `{head}`. If `{default}` moves, merge that default "
                    "branch into the spec branch without rebasing or adding unrelated commits. Rerun "
                    f"`bin/factory complete {d.spec}` to refresh integrated CI and these instructions before "
                    f"human approval and merge into `{default}`. Human merges at a head containing only those "
                    "default-branch merges are also recognized during closeout. Clean merges must match Git's "
                    "computed tree. Conflict resolutions are recorded explicitly as human-reviewed content; "
                    "inspect the entire resolution commits before merging. Other edits need fresh slice review.", "",
                    f"After merging every repository's final PR, rerun `bin/factory complete {d.spec}` "
                    "in the meta-repo to verify default-branch CI and clean up the worktrees.", END])
    return START + "\n" + neutralize_markdown("\n".join(section[1:-1])) + "\n" + END


def final_description(existing, section):
    body = existing or ""
    start, end = body.find(START), body.find(END)
    if body.count(START) != body.count(END) or body.count(START) > 1 or (start >= 0 and end < start):
        raise FactoryError("final spec PR has invalid factory markers; repair them before retrying")
    if start >= 0:
        body = body[:start] + section + body[end + len(END):]
    elif body.strip():
        body = body.rstrip() + "\n\n" + section
    else:
        body = section
    if len(body.encode()) > BODY_LIMIT:
        raise FactoryError("final spec PR description exceeds GitHub's limit; shorten the spec validation prose")
    return body


def unchanged_tip(d, repo, head):
    ref, _ = d.paths(repo)
    remote = git(ref, "ls-remote", "--heads", "origin", "refs/heads/" + d.target(repo))
    if not remote or remote.split()[0] != head:
        raise FactoryError(f"{repo}: spec branch changed after integration CI; rerun factory complete")


def final_ci(d, repo, s, head, config):
    gates = config.get("ready_checks", {}).get(repo)
    if not isinstance(gates, list) or not gates or not all(isinstance(g, str) and g for g in gates):
        raise FactoryError(f"configure ready_checks for {repo} before the final PR handoff")
    workflow_gates = [g for g in gates if " / " in g]
    standalone = [g for g in gates if g not in workflow_gates]
    deadline = time.monotonic() + config["timeout_seconds"]
    target = d.repos[repo]["url"]
    while True:
        reference = lookup(target, s, checks=True)
        if reference["state"] == "MERGED":
            d.reset_observations()
            d.confirm_integration(repo)
            return
        verify_pr(reference, s, d.repos[repo]["default"], head, draft=False)
        host = urlsplit(reference["url"]).hostname
        pr = graphql(host, PR_STATE, id=reference["id"])["node"]
        verify_pr(pr, s, d.repos[repo]["default"], head, draft=False)
        runs = workflow_runs(host, pr, head, {g.split(" / ", 1)[0] for g in workflow_gates})
        edit = d.load()["integration"]["repositories"][repo].get("description_edit")
        pending = check_workflows(target, pr, workflow_gates, runs, edit)
        pending.extend(pending_checks(reference, standalone))
        if not pending:
            unchanged_tip(d, repo, head)
            return
        wait_for(deadline, pr["url"], ", ".join(pending))


def finish_integration(d, workflows, config, settings, profile):
    d.reset_observations()
    data = d.load()
    pending = {}
    for repo, receipt in data["integration"]["repositories"].items():
        try:
            d.confirm_integration(repo, data)
        except AwaitingMerge:
            pending[repo] = workflows[repo]
    if not pending:
        return True
    integration_workflows = config.get("integration_workflows", {})
    selected = {repo: integration_workflows.get(repo, gate) for repo, gate in pending.items()}
    if any(not isinstance(g, dict) or g.get("event") not in {"push", "workflow_dispatch"}
           or not isinstance(g.get("workflow"), str) or not g["workflow"].strip() for g in selected.values()):
        raise FactoryError("integration_workflows must name a workflow and push or workflow_dispatch event")
    builds = verify_main_builds(d, selected, config["timeout_seconds"], integration=True)
    for repo, build in builds.items():
        unchanged_tip(d, repo, build["headSha"])
    saved = json.loads(settings.read_text())
    atomic_json(settings, dict(saved, profile=profile, integration_builds=builds))
    # No final PR is opened until every repository's integrated branch passed CI.
    for repo, build in builds.items():
        data = d.load()
        receipt = data["integration"]["repositories"][repo]
        head, target = build["headSha"], d.repos[repo]["url"]
        resolutions = []
        if receipt.get("head") and receipt["head"] != head:
            resolutions = d.check_default_merges(repo, receipt["head"], head, pr=receipt.get("pr"))
        s = dict(branch=data["integration"]["branch"], pr=receipt.get("pr"))
        pr = lookup(target, s)
        section = spec_description(d, data, repo, head, build, config, resolutions)
        unchanged_tip(d, repo, head)
        data = save_receipt(d, repo, data, head=receipt.get("head", head), current_head=head,
                            human_resolutions=resolutions, ci=build)
        if pr is None:
            body = final_description("", section)
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as description:
                    description.write(body + "\n")
                    description.flush()
                    run("gh", "pr", "create", "--repo", target, "--head", s["branch"],
                        "--base", d.repos[repo]["default"], "--title", f"feat({d.spec}): integrate specification",
                        "--body-file", description.name)
            except ValueError:
                if lookup(target, s) is None:
                    raise
            pr = lookup(target, s)
        verify_pr(pr, s, d.repos[repo]["default"], head, draft=False)
        data = save_receipt(d, repo, data, pr=pr["number"], url=pr["url"])
        host = urlsplit(pr["url"]).hostname
        full = graphql(host, PR_STATE, id=pr["id"])["node"]
        verify_pr(full, dict(s, pr=pr["number"]), d.repos[repo]["default"], head, draft=False)
        body = final_description(full["body"], section)
        if full["body"].strip() != body.strip():
            unchanged_tip(d, repo, head)
            workflow_names = {g.split(" / ", 1)[0] for g in config["ready_checks"][repo] if " / " in g}
            runs = workflow_runs(host, full, head, workflow_names)
            save_receipt(d, repo, data, description_edit={"previous": {name: row["id"] for name, row in runs.items()}})
            run("gh", "pr", "edit", pr["number"], "--repo", target, "--body-file", "-", input_text=body)
        print(f"Final spec PR for human review: {repo} {pr['url']}", flush=True)
    for repo, build in builds.items():
        receipt = d.load()["integration"]["repositories"][repo]
        final_ci(d, repo, dict(branch=d.target(repo), pr=receipt["pr"]), build["headSha"], config)
    print(f"Spec {d.spec} integrated and validated. Final PRs await human review and merge; worktrees retained.")
    return False
