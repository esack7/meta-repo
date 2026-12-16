"""Finalize a reviewed PR and request integration at its exact head."""

import json
import re
import time
from urllib.parse import urlsplit

from agents import FactoryError
from delivery import git, run
from drafts import draft_description, lookup, neutralize_markdown, pending_checks, verify_pr

PR_STATE = """query($id: ID!) {
  node(id: $id) { ... on PullRequest {
    number url state isDraft isCrossRepository headRefName headRefOid baseRefName body
    lastEditedAt reviewDecision mergeStateStatus isInMergeQueue isMergeQueueEnabled
    repository { nameWithOwner squashMergeAllowed mergeCommitAllowed rebaseMergeAllowed }
  } }
}"""
MERGE = """mutation($id: ID!, $head: GitObjectID!, $method: PullRequestMergeMethod!) {
  mergePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head, mergeMethod: $method}) {
    pullRequest { state }
  }
}"""
ENQUEUE = """mutation($id: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) { mergeQueueEntry { id } }
}"""
SECTION_START = "<!-- factory-description -->"
SECTION_END = "<!-- /factory-description -->"
BODY_LIMIT = 65_536

REVIEW_LINE = re.compile(r"^Reviewed commit:[^\n]*$", re.MULTILINE)


def graphql(host, query, **variables):
    args = ["gh", "api", "graphql", "--hostname", host, "-f", "query=" + query]
    for key, value in variables.items():
        args.extend(["-f", f"{key}={value}"])
    result = json.loads(run(*args))
    if result.get("errors"):
        raise FactoryError(str(result["errors"]))
    return result["data"]


def reviewed_description(s, criteria, head, rationale, limit=BODY_LIMIT, links=""):
    evidence = "\n".join(f"- {criteria[c]}\n  {s['evidence'][c]['check']}" for c in s["criteria"])
    rationale = neutralize_markdown(rationale)
    for marker in (SECTION_START, SECTION_END):
        rationale = rationale.replace(marker, marker.replace("<!--", "<\u200b!--"))
    rationale = REVIEW_LINE.sub(lambda m: m[0].replace("Reviewed commit:", "Reviewed commit\u200b:"), rationale)
    prefix = SECTION_START + "\n## Summary\n\n"
    suffix = f"\n\n## Verification\n\n{evidence}\n\nReviewed commit: `{head}`{links}\n{SECTION_END}"
    available = limit - len((prefix + suffix).encode())
    if available < 200:
        raise FactoryError("PR description evidence exceeds GitHub's limit; shorten the evidence or maintainer text")
    if len(rationale.encode()) > available:
        notice = "\n\nSee the automated review comment for the full rationale."
        rationale = rationale.encode()[:available-len(notice.encode())].decode(errors="ignore") + notice
    return prefix + rationale + suffix


def final_body(pr, spec, s, criteria, head, rationale, comment, previous):
    body = pr["body"].rstrip()
    links = f"\n\n[Automated review]({comment}) · [CI checks]({pr['url']}/checks)"
    legacy_previous = (previous or "").replace(SECTION_START + "\n", "").removesuffix("\n" + SECTION_END)
    start = body.find(SECTION_START)
    end = body.find(SECTION_END, start)
    if body.count(SECTION_START) != body.count(SECTION_END) or body.count(SECTION_START) > 1 or (start >= 0 and end < start):
        raise FactoryError("PR description has incomplete or duplicate factory markers; repair the markers before continuing")
    if start >= 0 and end >= 0:
        current = body[start:end + len(SECTION_END)]
        if current == reviewed_description(s, criteria, head, rationale):
            return body.strip()
        before, after = body[:start], body[end + len(SECTION_END):]
    elif legacy_previous and body.startswith(legacy_previous):
        # Migrate descriptions created before factory sections were marked.
        before, after = "", body[len(legacy_previous):]
        after = re.sub(r"^\s*\[Automated review\]\([^\n]+\) · \[CI checks\]\([^\n]+\)", "", after)
    elif body == draft_description(spec, s, head, criteria):
        before, after = "", ""
    else:
        # Preserve maintainer prose while removing its obsolete factory SHA line.
        before, after = REVIEW_LINE.sub("", body).rstrip() + "\n\n", ""
    limit = BODY_LIMIT - len((before + after).encode())
    section = reviewed_description(s, criteria, head, rationale, limit=limit, links=links)
    return (before + section + after).strip()


def workflow_runs(host, pr, head, workflows):
    if not workflows:
        return {}
    path = f"repos/{pr['repository']['nameWithOwner']}/actions/runs"
    result = json.loads(run("gh", "api", "--hostname", host, "--method", "GET", path,
                            "-f", "event=pull_request", "-f", "head_sha=" + head,
                            "-f", "branch=" + pr["headRefName"], "-f", "per_page=100"))
    latest = {}
    for row in result["workflow_runs"]:
        if (row["name"] in workflows and row["head_sha"] == head and row["event"] == "pull_request"
                and any(p["number"] == pr["number"] for p in row["pull_requests"])):
            name = row["name"]
            if name not in latest or row["id"] > latest[name]["id"]:
                latest[name] = row
    return latest


def check_workflows(target, pr, gates, runs, edit):
    pending = []
    jobs_by_run = {}
    for gate in gates:
        workflow, job = gate.split(" / ", 1)
        row = runs.get(workflow)
        if (not row or row["created_at"] < (pr["lastEditedAt"] or "")
                or (edit and row["id"] <= edit["previous"].get(workflow, 0))):
            pending.append(gate)
            continue
        if row["status"] != "completed":
            pending.append(gate)
            continue
        if row["conclusion"] != "success":
            raise FactoryError(f"{gate}: {row['conclusion']} on {row['html_url']}")
        if row["id"] not in jobs_by_run:
            jobs_by_run[row["id"]] = json.loads(run("gh", "run", "view", row["id"], "--repo", target,
                                                    "--json", "jobs"))["jobs"]
        matches = [j for j in jobs_by_run[row["id"]] if j["name"] == job]
        if len(matches) != 1 or matches[0]["conclusion"] != "success":
            raise FactoryError(f"{gate}: missing or unsuccessful job on {row['html_url']}")
    return pending


def wait_for(deadline, url, reason):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FactoryError(f"{url}: still waiting for {reason}. Rerun factory complete to continue.")
    print(f"Waiting for {reason} on {url}", flush=True)
    time.sleep(min(10, remaining))


def post_merge_workflows(config, slices):
    configured = config.get("post_merge_workflows", {})
    workflows = {}
    for repo in sorted({s["repo"] for s in slices}):
        gate = configured.get(repo) if isinstance(configured, dict) else None
        if (not isinstance(gate, dict) or not isinstance(gate.get("workflow"), str)
                or not gate["workflow"].strip() or gate.get("event") not in {"push", "workflow_dispatch"}):
            raise FactoryError(f"configure post_merge_workflows for {repo} with a workflow and a default-branch event")
        workflows[repo] = gate
    return workflows


def verify_main_builds(d, workflows, timeout, *, integration=False):
    if type(timeout) is not int or timeout <= 0:
        raise FactoryError("timeout_seconds must be a positive integer")
    evidence = {}
    for repo, gate in workflows.items():
        target = d.repos[repo]["url"]
        base = d.target(repo) if integration else d.repos[repo]["default"]
        ref, _ = d.paths(repo)
        # reconcile has freshly fetched this ref and proved every integration is reachable.
        head = git(ref, "rev-parse", "refs/remotes/origin/" + base)
        workflow, event = gate["workflow"], gate["event"]
        label = f"{repo} {base}@{head} ({workflow})"
        deadline = time.monotonic() + timeout
        while True:
            rows = json.loads(run("gh", "run", "list", "--repo", target, "--workflow", workflow,
                                  "--event", event, "--branch", base, "--commit", head, "--limit", "1",
                                  "--json", "databaseId,attempt,headSha,headBranch,event,status,conclusion,url"))
            row = next((r for r in rows if r["headSha"] == head and r["headBranch"] == base
                        and r["event"] == event), None)
            if row and row["status"] == "completed":
                if row["conclusion"] != "success":
                    raise FactoryError(f"{label}: post-merge CI finished with {row['conclusion']}: {row['url']}. "
                                       "Resolve the failure and rerun factory complete.")
                evidence[repo] = dict(row, workflow=workflow)
                print(f"Post-merge CI passed: {label} {row['url']}", flush=True)
                break
            reason = f"{event} run on {label}"
            if event == "workflow_dispatch" and not row:
                raise FactoryError(f"Run {workflow} on {repo}/{base} at {head}, then rerun factory complete.")
            wait_for(deadline, row["url"] if row else target, reason)
    return evidence


def merge_reviewed(d, j, s, reference, rationale, validate):
    st = j.state
    head = st["head"]
    target = d.repos[s["repo"]]["url"]
    base = d.target(s["repo"])
    host = urlsplit(reference["url"]).hostname
    node = reference["id"]
    workflow_gates = [g for g in st["ready_checks"] if " / " in g]
    workflows = {g.split(" / ", 1)[0] for g in workflow_gates}
    standalone = [g for g in st["ready_checks"] if g not in workflow_gates]
    deadline = time.monotonic() + st["ci_timeout"]
    submitted = False
    saw_queue = False
    missing_queue_polls = 0
    while True:
        pr = graphql(host, PR_STATE, id=node)["node"]
        if pr["state"] == "MERGED":
            return  # reconcile independently proves the merged head, base and integration commit
        verify_pr(pr, s, base, draft=False)
        if pr["headRefOid"] != head:
            return  # The scheduler will fetch and review the new head before merging.
        if pr["reviewDecision"] in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
            raise FactoryError(f"{pr['url']}: {pr['reviewDecision']}; resolve the required review and rerun complete")
        if pr["isInMergeQueue"]:
            saw_queue = True
            missing_queue_polls = 0
            wait_for(deadline, pr["url"], "the merge queue")
            continue
        if saw_queue:
            missing_queue_polls += 1
            if missing_queue_polls < 3:
                wait_for(deadline, pr["url"], "GitHub to confirm the queue result")
                continue
            raise FactoryError(f"{pr['url']}: merge request is no longer queued and the PR is open; inspect GitHub")
        if submitted:
            wait_for(deadline, pr["url"], "GitHub to confirm the merge request")
            continue
        runs = workflow_runs(host, pr, head, workflows)
        body = final_body(pr, d.spec, s, st["expected"]["criteria"], head, rationale,
                          st["review_comment_url"], st.get("previous_description"))
        edit = j.state.get("completion_edit")
        if pr["body"].strip() != body:
            validate()
            if graphql(host, PR_STATE, id=node)["node"] != pr:
                wait_for(deadline, pr["url"], "a stable PR description")
                continue
            edit = {"previous": {name: row["id"] for name, row in runs.items()}}
            j.save("ready", completion_edit=edit)
            run("gh", "pr", "edit", s["pr"], "--repo", target, "--body-file", "-", input_text=body)
            continue
        pending = check_workflows(target, pr, workflow_gates, runs, edit)
        checks = lookup(target, s, checks=True)
        if checks["state"] != pr["state"] or checks["headRefOid"] != head:
            wait_for(deadline, pr["url"], "consistent PR head and state")
            continue
        verify_pr(checks, s, base, head, draft=False)
        if standalone:
            # At this boundary contradictory reports cannot authorize a merge.
            for check in checks["statusCheckRollup"]:
                name = check.get("context") or check.get("name")
                if name in standalone and not check.get("workflowName"):
                    pending.extend(pending_checks(dict(checks, statusCheckRollup=[check]), [name]))
            pending.extend(pending_checks(checks, standalone))
        if pending or pr["mergeStateStatus"] == "UNKNOWN":
            wait_for(deadline, pr["url"], ", ".join(pending) or "GitHub mergeability")
            continue
        if pr["mergeStateStatus"] in {"UNSTABLE", "BLOCKED"} and any(
                (c.get("status") != "COMPLETED" if c.get("__typename") != "StatusContext"
                 else c.get("state") in {"PENDING", "EXPECTED"})
                for c in checks["statusCheckRollup"]):
            wait_for(deadline, pr["url"], "remaining PR checks")
            continue
        queue = pr["isMergeQueueEnabled"]
        if pr["mergeStateStatus"] not in ({"CLEAN", "HAS_HOOKS", "BLOCKED"} if queue else {"CLEAN", "HAS_HOOKS"}):
            if graphql(host, PR_STATE, id=node)["node"] != pr:
                wait_for(deadline, pr["url"], "consistent GitHub mergeability")
                continue
            raise FactoryError(f"{pr['url']}: merge state {pr['mergeStateStatus']}; resolve the repository requirement")
        validate()
        # CI lookups can take time. Recheck the description, base, queue and review decision.
        if graphql(host, PR_STATE, id=node)["node"] != pr:
            wait_for(deadline, pr["url"], "a stable PR")
            continue
        try:
            if queue:
                graphql(host, ENQUEUE, id=node, head=head)
            else:
                repository = pr["repository"]
                methods = (("squashMergeAllowed", "SQUASH"), ("mergeCommitAllowed", "MERGE"),
                           ("rebaseMergeAllowed", "REBASE"))
                method = next((method for field, method in methods if repository[field]), None)
                if not method:
                    raise FactoryError(f"{pr['url']}: no merge method available")
                graphql(host, MERGE, id=node, head=head, method=method)
        except ValueError as exc:
            # GitHub may have committed the mutation before the response was lost.
            observed = graphql(host, PR_STATE, id=node)["node"]
            if observed["state"] == "MERGED" or observed["headRefOid"] != head:
                return
            if not observed["isInMergeQueue"]:
                raise FactoryError(f"{pr['url']}: GitHub refused or could not confirm the merge: {exc}") from exc
        submitted = True
