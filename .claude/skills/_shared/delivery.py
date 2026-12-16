#!/usr/bin/env python3
"""Tracked delivery state and guarded slice operations. Python standard library only."""

import argparse
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import package_evidence

SHARED = Path(__file__).resolve().parent
STATES = {"planned", "implementing", "review", "blocked", "merged", "verified"}
SLUG = r"[a-z0-9][a-z0-9-]*"
HELD_LOCKS = set()


class AwaitingMerge(ValueError):
    """The remote history does not yet contain the reviewed change."""


@contextmanager
def exclusive(directory):
    """Keep the lease through outstanding child operations, even if the parent dies."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"another operation is active in {directory}") from exc
        HELD_LOCKS.add(fd)
        yield
    finally:
        HELD_LOCKS.discard(fd)
        os.close(fd)


def run(*args, cwd=None, input_text=None):
    p = subprocess.run([str(a) for a in args], cwd=cwd, input=input_text, text=True,
                       capture_output=True, pass_fds=tuple(HELD_LOCKS))
    if p.returncode:
        raise ValueError(
            p.stderr.strip() or p.stdout.strip() or f"command failed: {args[0]}"
        )
    return p.stdout.strip()


def git(path, *args):
    return run("git", "-C", path, *args)


def is_ancestor(path, commit, ref):
    p = subprocess.run(["git", "-C", path, "merge-base", "--is-ancestor", commit, ref],
                       text=True, capture_output=True, pass_fds=tuple(HELD_LOCKS))
    if p.returncode not in (0, 1):
        raise ValueError(p.stderr.strip() or "cannot read Git ancestry")
    return p.returncode == 0


def merge_tree(path, first, second):
    result = subprocess.run(["git", "-C", path, "merge-tree", "--write-tree", first, second],
                            text=True, capture_output=True, pass_fds=tuple(HELD_LOCKS))
    lines = result.stdout.splitlines()
    if result.returncode not in (0, 1) or not lines or not re.fullmatch(r"[0-9a-f]{40}", lines[0]):
        raise ValueError("cannot verify the default-branch merge tree; Git with merge-tree --write-tree support "
                         "is required: " + (result.stderr.strip() or "unexpected merge-tree output")[:1000])
    return lines[0], result.returncode == 1


def eligible_predecessor(s):
    # Manually managed delivery records can advance immediately after merge.
    return s["status"] == "verified" or (s["status"] == "merged" and
                                         not (s.get("merge_evidence") or s.get("package_checks")))


def integration_identity(data):
    integration = data.get("integration", {})
    return integration.get("branch"), {repo: row["base_commit"]
                                      for repo, row in integration.get("repositories", {}).items()}


def atomic_json(path, value):
    fd, tmp = tempfile.mkstemp(prefix=".delivery-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Delivery:
    def __init__(self, project_map, spec):
        if not re.fullmatch(SLUG, spec):
            raise ValueError("invalid spec name")
        self.project_map = Path(project_map).resolve(strict=True)
        self.root = self.project_map.parent
        expected = self.root / "specs" / spec
        self.directory = expected.resolve(strict=True)
        if self.directory != expected:
            raise ValueError("spec directory must not be a symlink")
        self.path = self.directory / "delivery.json"
        if self.path.is_symlink():
            raise ValueError("delivery.json must not be a symlink")
        self.spec = spec
        names = run(
            "sh",
            SHARED / "parse-repos-txt.sh",
            self.directory / "repos.txt",
            "--validate-map",
            self.project_map,
        ).splitlines()
        self.repos = {}
        self.reset_observations()
        for name in names:
            record = run(
                "sh", SHARED / "extract-project-map.sh", self.project_map, "--get", name
            ).split("\t")
            self.repos[name] = {"url": record[1], "default": record[2]}

    def load(self):
        if not self.path.exists():
            raise ValueError(
                "delivery tracking is disabled: initialize delivery.json with spec-status ... init, then record its slices and evidence"
            )
        data = json.loads(self.path.read_text())
        self.validate(data)
        return data

    def validate(self, data):
        if not isinstance(data, dict):
            raise ValueError("delivery record must be an object")
        if data.get("version") != 1 or data.get("spec") != self.spec:
            raise ValueError("unsupported delivery version or mismatched spec")
        if not isinstance(data.get("criteria"), dict) or not isinstance(
            data.get("slices"), list
        ):
            raise ValueError("criteria must be an object and slices an array")
        integration = data.get("integration")
        if integration is not None:
            if (not isinstance(integration, dict) or integration.get("branch") != f"spec/{self.spec}/main"
                    or not isinstance(integration.get("repositories"), dict)
                    or not set(integration["repositories"]).issubset({s["repo"] for s in data["slices"]})):
                raise ValueError("integration must record the spec branch and only repositories with slices")
            for repo, receipt in integration["repositories"].items():
                if repo not in self.repos or integration["branch"] == self.repos[repo]["default"]:
                    raise ValueError("spec integration branch cannot be the configured default branch")
                if not isinstance(receipt, dict) or not re.fullmatch(r"[0-9a-f]{40}", receipt.get("base_commit", "")):
                    raise ValueError("integration requires the original full base commit")
                if receipt.get("pr") is not None and (type(receipt["pr"]) is not int or receipt["pr"] <= 0):
                    raise ValueError("integration PR must be a positive integer")
                for field in ("head", "current_head"):
                    if receipt.get(field) is not None and not re.fullmatch(r"[0-9a-f]{40}", receipt[field]):
                        raise ValueError(f"integration {field} must be a full commit")
                resolutions = receipt.get("human_resolutions", [])
                if (not isinstance(resolutions, list) or any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{40}", h)
                                                            for h in resolutions)):
                    raise ValueError("human_resolutions must list full conflict-resolution commit IDs")
                if not isinstance(receipt.get("merge_evidence", {}), dict):
                    raise ValueError("integration merge_evidence must be an object")
        for key, description in data["criteria"].items():
            if (
                not re.fullmatch(SLUG, key)
                or not isinstance(description, str)
                or not description.strip()
            ):
                raise ValueError("criteria need slug IDs and nonempty descriptions")
        seen, branches, start_orders = set(), set(), set()
        for s in data["slices"]:
            if not isinstance(s, dict):
                raise ValueError("each slice must be an object")
            sid = s["id"]
            if not re.fullmatch(SLUG, sid) or sid in seen:
                raise ValueError("invalid or duplicate slice ID")
            # Ordered dependencies eliminate cycles and make next-action selection stable.
            if not isinstance(s["depends_on"], list) or any(
                d not in seen for d in s["depends_on"]
            ):
                raise ValueError(f"{sid}: dependencies must reference earlier slices")
            seen.add(sid)
            if s["repo"] not in self.repos or s["status"] not in STATES:
                raise ValueError(f"{sid}: invalid repo or status")
            if (
                not isinstance(s["criteria"], list)
                or not s["criteria"]
                or any(c not in data["criteria"] for c in s["criteria"])
            ):
                raise ValueError(f"{sid}: assign known acceptance criteria")
            if s.get("pr") is not None and (type(s["pr"]) is not int or s["pr"] <= 0):
                raise ValueError(
                    "PR must be a positive number in the selected repository"
                )
            if "pr_title" in s:
                title = s["pr_title"]
                if not isinstance(title, str) or not title.strip() or title.splitlines() != [title] or "\0" in title:
                    raise ValueError(f"{sid}: pr_title must be a nonempty single line")
            start_order = s.get("start_order")
            if start_order is not None:
                if (
                    type(start_order) is not int
                    or start_order <= 0
                    or start_order in start_orders
                    or not s.get("branch")
                ):
                    raise ValueError(
                        f"{sid}: start_order must be a unique positive integer on a started slice"
                    )
                start_orders.add(start_order)
            branch = s.get("branch")
            if branch:
                run("git", "check-ref-format", "--branch", branch)
                if (
                    branch == self.repos[s["repo"]]["default"]
                    or (integration and branch == integration["branch"])
                    or (s["repo"], branch) in branches
                ):
                    raise ValueError(
                        "slice branches must be unique and cannot be the default branch"
                    )
                branches.add((s["repo"], branch))
            if (
                s["status"] in {"implementing", "review", "merged", "verified"}
                and not branch
            ):
                raise ValueError(f"{sid}: status requires a registered branch")
            evidence = s.get("evidence", {})
            if not isinstance(evidence, dict):
                raise ValueError("evidence must be an object")
            for criterion, item in evidence.items():
                if (
                    criterion not in s["criteria"]
                    or not re.fullmatch(r"[0-9a-f]{40}", item["commit"])
                    or not item["check"].strip()
                ):
                    raise ValueError(
                        f"{sid}: invalid evidence; use a full commit and concrete check"
                    )
            if s["status"] == "verified" and set(evidence) != set(s["criteria"]):
                raise ValueError(
                    f"{sid}: verified requires evidence for every assigned criterion"
                )
            if s["status"] == "blocked" and not s.get("note", "").strip():
                raise ValueError(f"{sid}: blocked requires a reason and next action")
        if not isinstance(data.get("working_agreement"), str):
            raise ValueError("working_agreement must record the user-authorized scope")
        by_id = {s["id"]: s for s in data["slices"]}
        for s in data["slices"]:
            list(package_evidence.gates(s, by_id))
            if not isinstance(s.get("package_evidence", []), list):
                raise ValueError("package_evidence must be a list of package reports")
            if not isinstance(s.get("merge_evidence", {}), dict):
                raise ValueError("merge_evidence must be an object")

    def target(self, repo, data=None):
        data = self.load() if data is None else data
        integration = data.get("integration")
        return integration["branch"] if integration else self.repos[repo]["default"]

    def reset_observations(self, repo=None):
        # One fetched verification snapshot, never a cache across complete's iterations.
        self._pr_observations = {k: v for k, v in getattr(self, "_pr_observations", {}).items() if repo and k[0] != repo}
        self._final_observations = {k: v for k, v in getattr(self, "_final_observations", {}).items() if repo and k[0] != repo}

    def target_ref(self, repo):
        data = self.load()
        receipt = data.get("integration", {}).get("repositories", {}).get(repo, {})
        # A human-merged final PR may have had its source branch deleted by GitHub.
        if receipt.get("pr") and receipt.get("head"):
            try:
                proof = self.confirm_integration(repo, data)
            except AwaitingMerge:
                if receipt.get("merge_evidence"):
                    raise ValueError(f"{repo}: recorded final merge is no longer confirmed")
            else:
                return proof["head"]
        return "refs/remotes/origin/" + self.target(repo, data)

    def integration_errors(self, data):
        errors = []
        integration = data.get("integration", {})
        pending = {s["repo"] for s in data["slices"]} - set(integration.get("repositories", {})) if integration else set()
        for repo in sorted(pending):
            errors.append(f"{repo}: spec integration branch is not prepared; rerun factory complete")
        for repo, receipt in data.get("integration", {}).get("repositories", {}).items():
            if not receipt.get("merge_evidence"):
                errors.append(f"{repo}: final spec PR awaits human review and merge into {self.repos[repo]['default']}")
            else:
                proof = receipt["merge_evidence"]
                if (proof.get("reviewed_head", proof.get("head")) != receipt.get("head") or proof.get("pr") != receipt.get("pr")
                        or proof.get("base") != self.repos[repo]["default"]):
                    errors.append(f"{repo}: final spec merge evidence is stale")
        return errors

    def confirm_integration(self, repo, data=None):
        data = self.load() if data is None else data
        integration = data["integration"]
        receipt = integration["repositories"][repo]
        if not receipt.get("pr") or not receipt.get("head"):
            raise AwaitingMerge(f"{repo}: final spec PR has not been opened")
        base = self.repos[repo]["default"]
        ref, _ = self.paths(repo)
        default_tip = git(ref, "rev-parse", "refs/remotes/origin/" + base)
        key = (repo, receipt["head"], receipt["pr"], default_tip)
        if key in self._final_observations:
            proof = self._final_observations[key]
            if isinstance(proof, str):
                raise AwaitingMerge(proof)
            if receipt.get("merge_evidence") and receipt["merge_evidence"] != proof:
                raise ValueError(f"{repo}: final spec merge proof changed")
            return proof
        p = self.pull_request(repo, integration["branch"], None, receipt["pr"], base)
        if p["state"] == "OPEN":
            self.check_default_merges(repo, receipt["head"], p["headRefOid"], default_tip, receipt["pr"])
            reason = f"{repo}: final spec PR #{receipt['pr']} awaits human merge"
            self._final_observations[key] = reason
            raise AwaitingMerge(reason)
        if p["state"] != "MERGED" or not p.get("mergeCommit"):
            raise ValueError(f"{repo}: final spec PR is not merged")
        commit = p["mergeCommit"]["oid"]
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or not is_ancestor(ref, commit, default_tip):
            raise ValueError(f"{repo}: final spec merge is absent from the fetched default branch")
        # Exclude the final integration itself when establishing which commits came
        # from the default branch. Its current tip would also contain unreviewed PR edits.
        trusted_default = git(ref, "rev-parse", commit + "^1")
        resolutions = self.check_default_merges(repo, receipt["head"], p["headRefOid"], trusted_default, receipt["pr"])
        proof = dict(head=p["headRefOid"], base=base, commit=commit, method="pull_request", pr=receipt["pr"])
        if p["headRefOid"] != receipt["head"]:
            proof["reviewed_head"] = receipt["head"]
        if resolutions:
            proof["human_resolutions"] = resolutions
        if receipt.get("merge_evidence") and receipt["merge_evidence"] != proof:
            raise ValueError(f"{repo}: final spec merge proof changed")
        self._final_observations[key] = proof
        return proof

    def check_default_merges(self, repo, reviewed, actual, trusted_default=None, pr=None):
        if actual == reviewed:
            return []
        ref, _ = self.paths(repo)
        if not re.fullmatch(r"[0-9a-f]{40}", actual):
            raise ValueError(f"{repo}: final PR head differs from the reviewed head and is invalid")
        try:
            git(ref, "cat-file", "-e", actual + "^{commit}")
        except ValueError:
            try:
                if pr:
                    git(ref, "fetch", "--no-tags", "origin", f"refs/pull/{pr}/head")
                git(ref, "cat-file", "-e", actual + "^{commit}")
            except ValueError as exc:
                raise ValueError(f"{repo}: final PR head differs from the reviewed head and its exact history "
                                 f"cannot be verified: {exc}") from exc
        trusted_default = trusted_default or "refs/remotes/origin/" + self.repos[repo]["default"]
        cursor = actual
        resolutions = []
        for _ in range(256):
            if cursor == reviewed:
                return list(reversed(resolutions))
            parents = git(ref, "rev-list", "--parents", "-n", "1", cursor).split()[1:]
            if len(parents) != 2 or not is_ancestor(ref, parents[1], trusted_default):
                break
            expected, conflict = merge_tree(ref, *parents)
            if conflict:
                # The entire resolution commit is attributed to the human reviewer,
                # not certified as preserving the independently reviewed content.
                resolutions.append(cursor)
            elif git(ref, "rev-parse", cursor + "^{tree}") != expected:
                raise ValueError(f"{repo}: merge {cursor} contains changes beyond Git's clean merge tree; "
                                 "new edits require fresh review")
            cursor = parents[0]
        raise ValueError(f"{repo}: final PR head differs from the reviewed head; only merges from the configured "
                         "default branch are accepted. New edits or rebases require fresh review.")

    def paths(self, name):
        ref = self.root / "repos" / name
        wt = self.directory / "repos" / name
        for path in (ref, wt):
            if path.resolve() != path:
                raise ValueError(f"unsafe repository path: {path}")
        if git(ref, "remote", "get-url", "origin") != self.repos[name]["url"]:
            raise ValueError(f"origin mismatch: {name}")
        return ref, wt

    def registered_worktree(self, name):
        ref, wt = self.paths(name)
        if f"worktree {wt}\n" not in git(ref, "worktree", "list", "--porcelain") + "\n":
            raise ValueError(
                f"{name}: expected registered worktree at {wt}; run prepare-spec"
            )
        return ref, wt

    def evidence_errors(self, data):
        errors = []
        by_id = {s["id"]: s for s in data["slices"]}
        for s in data["slices"]:
            if s["status"] != "verified":
                continue
            try:
                ref, _ = self.paths(s["repo"])
                head = git(ref, "rev-parse", "--verify", "refs/heads/" + s["branch"] + "^{commit}")
                if s.get("merge_evidence") and s["merge_evidence"].get("head") != head:
                    raise ValueError("merge evidence is stale for the current branch head")
                self.check_acceptance(s, data["criteria"], head)
                package_evidence.require_reports(s, by_id)
            except ValueError as exc:
                errors.append(
                    f"{s['id']}: evidence is missing or no longer on its branch: {exc}"
                )
        return errors

    def check_acceptance(self, s, criteria, head):
        if set(s.get("evidence", {})) != set(s["criteria"]):
            raise ValueError("missing reviewed evidence for one or more assigned criteria")
        for c, e in s["evidence"].items():
            if e["commit"] != head:
                raise ValueError("evidence is stale for the current branch head")
            if "criterion" in e and (e["criterion"] != criteria[c] or
                                     e.get("commands") != s.get("factory_checks", {}).get(c)):
                raise ValueError(f"{c}: criterion or commands changed after review")
        _, wt = self.paths(s["repo"])
        if wt.exists():
            self.registered_worktree(s["repo"])
            if git(wt, "symbolic-ref", "--short", "HEAD") == s["branch"] and git(wt, "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("reviewed worktree has uncommitted edits")

    def completion_errors(self, data, *, include_integration=True):
        errors = self.evidence_errors(data)
        if include_integration:
            errors.extend(self.integration_errors(data))
        if not data["criteria"] or not data["slices"]:
            errors.append(
                "acceptance criteria and delivery slices have not been planned"
            )
        for s in data["slices"]:
            if s["status"] != "verified":
                errors.append(
                    f"{s['id']}: {s['status']} (needs merged work and verified evidence)"
                )
        covered = {
            c
            for s in data["slices"]
            if s["status"] == "verified"
            for c in s["criteria"]
        }
        errors.extend(
            f"{c}: no verified slice" for c in data["criteria"] if c not in covered
        )
        return errors

    def pr_state(self, s, *, allow_open_head=False):
        if not s.get("pr"):
            raise ValueError(f"{s['id']}: no PR recorded")
        ref, _ = self.paths(s["repo"])
        head = git(ref, "rev-parse", "refs/heads/" + s["branch"])
        p = self.pull_request(s["repo"], s["branch"], None if allow_open_head else head,
                              s["pr"], self.target(s["repo"]), s["id"])
        if allow_open_head and p["state"] != "OPEN" and p["headRefOid"] != head:
            raise ValueError(f"{s['id']}: PR head differs from retained local branch")
        return p

    def pull_request(self, repo, branch, head, number, base, label=None):
        ref, _ = self.paths(repo)
        label = label or repo
        key = (repo, branch, number, base)
        p = self._pr_observations.get(key)
        if p is None:
            p = json.loads(
                run(
                    "gh", "pr", "view", str(number), "--repo", self.repos[repo]["url"],
                    "--json", "state,isCrossRepository,headRefName,headRefOid,baseRefName,mergeCommit,url",
                    cwd=ref,
                )
            )
            self._pr_observations[key] = p
        if (
            p["isCrossRepository"] or p["headRefName"] != branch
            or p["baseRefName"] != base
        ):
            raise ValueError(f"{label}: PR branch/base mismatch")
        if head is not None and p["headRefOid"] != head:
            raise ValueError(f"{label}: PR head differs from retained local branch or integrated head")
        return p

    def merged(self, s, *, require_pr=False):
        ref, _ = self.paths(s["repo"])
        base = self.target_ref(s["repo"])
        head = git(ref, "rev-parse", "--verify", "refs/heads/" + s["branch"] + "^{commit}")
        proof = {"head": head, "base": self.target(s["repo"])}
        if not (s.get("pr") and require_pr):
            if is_ancestor(ref, head, base):
                return dict(proof, commit=head, method="ancestry")
            if not s.get("pr"):
                raise AwaitingMerge(f"{s['id']}: head is not on the target branch; no PR recorded")
        p = self.pr_state(s)
        if p["state"] == "OPEN":
            raise AwaitingMerge(f"{s['id']}: PR #{s['pr']} is open")
        if p["state"] != "MERGED" or not p.get("mergeCommit"):
            raise ValueError(f"{s['id']}: PR is not merged")
        commit = p["mergeCommit"]["oid"]
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"{s['id']}: invalid PR merge commit")
        try:
            git(ref, "merge-base", "--is-ancestor", commit, base)
        except ValueError as exc:
            raise ValueError(f"{s['id']}: PR merge commit is absent from the fetched target branch") from exc
        return dict(proof, commit=commit, method="pull_request", pr=s["pr"])

    def confirm_merge(self, s, *, require_pr=False):
        recorded = s.get("merge_evidence")
        actual = self.merged(s, require_pr=bool(recorded) or require_pr)
        if recorded and actual != recorded:
            raise ValueError(f"{s['id']}: recorded merge proof changed; reconcile the spec")
        return actual


def registered_plan(planned, sid, branch):
    data = deepcopy(planned)
    s = next((s for s in data["slices"] if s["id"] == sid), None)
    if not s or s["status"] != "planned" or s.get("branch"):
        raise ValueError("slice registration requires a planned slice")
    order = max((x.get("start_order") or 0 for x in data["slices"]), default=0) + 1
    s.update(branch=branch, status="implementing", start_order=order)
    return data


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("project_map")
    p.add_argument("spec")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("check-amend")
    sub.add_parser("prepare-integration", help="create recorded remote spec branches for factory complete")
    status = sub.add_parser("status")
    status.add_argument(
        "--remote",
        action="store_true",
        help="query GitHub; never fetch or mutate state",
    )
    status.add_argument("--json", action="store_true")
    start = sub.add_parser("start")
    start.add_argument("slice")
    start.add_argument("--branch-prefix", default="codex", help="branch namespace, default codex")
    start.add_argument("--factory-attempt", help="store a recoverable factory start receipt")
    start.add_argument("--expect-record-stdin", action="store_true",
                       help="start only if the delivery record still matches the supplied plan")
    start.add_argument("--json", action="store_true", help="return the starting commit and registered plan")
    handoff = sub.add_parser("local-handoff", help="record a factory result from stdin")
    handoff.add_argument("slice")
    attach = sub.add_parser("record-pr", aliases=["record-draft"], help="attach a checked PR to a reviewed slice")
    attach.add_argument("slice")
    recover = sub.add_parser("recover-interrupt", help="reopen an interrupted legacy factory slice")
    recover.add_argument("slice")
    sub.add_parser("renew-review", help="recheck an advanced PR head").add_argument("slice")
    close = sub.add_parser("check-close")
    close.add_argument("--tested-base-heads", type=json.loads)
    close.add_argument("--offline", action="store_true")
    close.add_argument("--worktrees-only", action="store_true")
    active = sub.add_parser("active-branch")
    active.add_argument("repo")
    branch = sub.add_parser("branch")
    branch.add_argument("repo")
    branch.add_argument("branch")
    safe = sub.add_parser("merged-branch")
    safe.add_argument("repo")
    safe.add_argument("branch")
    return p


def execute(args):
    d = Delivery(args.project_map, args.spec)
    if args.command == "init":
        if d.path.exists():
            raise ValueError("delivery.json already exists; left unchanged")
        atomic_json(
            d.path,
            {
                "version": 1,
                "spec": args.spec,
                "working_agreement": "",
                "criteria": {},
                "slices": [],
            },
        )
        print(f"initialized {d.path}; plan criteria and slices before implementation")
        return
    data = d.load()
    if args.command == "check-amend":
        if data["slices"]:
            raise ValueError("cannot amend repository selection after slices are recorded")
        return
    if args.command == "prepare-integration":
        from integration import prepare
        prepare(d)
        return
    if args.command in {"local-handoff", "record-pr", "record-draft", "recover-interrupt", "renew-review"}:
        result = json.load(sys.stdin)
        if data != result["expected"]:
            raise ValueError("delivery record changed during this run; reconcile the handoff")
        s = next((s for s in data["slices"] if s["id"] == args.slice), None)
        expected_status = {"record-pr": "review", "record-draft": "review", "recover-interrupt": "blocked",
                           "renew-review": "review", "local-handoff": "implementing"}[args.command]
        if not s or s["status"] != expected_status:
            raise ValueError(f"handoff requires a slice in {expected_status}")
        _, wt = d.registered_worktree(s["repo"])
        head = git(wt, "rev-parse", "HEAD")
        if git(wt, "symbolic-ref", "--short", "HEAD") != s["branch"] or head != result["head"]:
            raise ValueError("slice branch or commit changed before handoff")
        if args.command == "renew-review":
            if not s.get("pr") or git(wt, "status", "--porcelain", "--untracked-files=all"):
                raise ValueError("fresh review requires a clean registered PR branch")
            s.update(status="implementing", note="Rechecking updated PR head", evidence={})
            s.pop("package_evidence", None)
            d.validate(data)
            atomic_json(d.path, data)
            return
        if args.command == "recover-interrupt":
            if not s["note"].startswith("interrupted\n") or s.get("evidence"):
                raise ValueError("only an interrupted pre-journal factory run can be reopened")
            s["status"] = "implementing"
            d.validate(data)
            atomic_json(d.path, data)
            return
        if args.command in {"record-pr", "record-draft"}:
            if (type(result["pr"]) is not int or result["pr"] <= 0 or s.get("pr") not in (None, result["pr"])
                    or git(wt, "status", "--porcelain", "--untracked-files=all")
                    or set(s["evidence"]) != set(s["criteria"])
                    or any(e["commit"] != head for e in s["evidence"].values())):
                raise ValueError("PR handoff requires current reviewed evidence and a clean branch")
            s.update(pr=result["pr"], note=result["note"])
            d.validate(data)
            atomic_json(d.path, data)
            return
        status, evidence = result["status"], result["evidence"]
        if status == "review":
            if git(wt, "status", "--porcelain", "--untracked-files=all") or set(evidence) != set(s["criteria"]):
                raise ValueError("review requires a clean worktree and evidence for every criterion")
            if any(record["commit"] != head for record in evidence.values()):
                raise ValueError("evidence must match the reviewed head")
        elif status != "blocked" or evidence:
            raise ValueError("local handoff must request review or record a blocker")
        s.update(status=status, note=result["note"], evidence=evidence)
        if "package_evidence" in result:
            s["package_evidence"] = result["package_evidence"]
        d.validate(data)
        atomic_json(d.path, data)
        return
    if args.command == "active-branch":
        if args.repo not in d.repos:
            raise ValueError("repository not selected")
        started = [
            s for s in data["slices"] if s["repo"] == args.repo and s.get("branch")
        ]
        active = [
            s for s in started if s["status"] in {"implementing", "review", "blocked"}
        ]
        if len(active) > 1:
            raise ValueError(
                f"{args.repo}: multiple active slices; reconcile their statuses before reopening"
            )
        if active:
            chosen = active[0]
        elif len(started) <= 1:
            chosen = started[0] if started else None
        elif any(s.get("start_order") is None for s in started):
            raise ValueError(
                f"{args.repo}: start order is unknown; add start_order to older registered slices before reopening"
            )
        else:
            chosen = max(started, key=lambda s: s["start_order"])
        print(chosen["branch"] if chosen else f"feature/{d.spec}")
        return
    if args.command in {"branch", "merged-branch"}:
        s = next(
            (
                s
                for s in data["slices"]
                if s["repo"] == args.repo and s.get("branch") == args.branch
            ),
            None,
        )
        if not s:
            raise ValueError("branch is not registered in delivery.json")
        if args.command == "merged-branch":
            d.merged(s)
        return
    if args.command == "check-close":
        if args.tested_base_heads is not None:
            heads = args.tested_base_heads
            if not isinstance(heads, dict) or set(heads) != {s["repo"] for s in data["slices"]}:
                raise ValueError("post-merge CI evidence must cover every repository with slices")
            for repo, tested in heads.items():
                ref, _ = d.paths(repo)
                base = d.repos[repo]["default"]
                if git(ref, "rev-parse", "refs/remotes/origin/" + base) != tested:
                    raise ValueError(f"{repo}/{base} changed after post-merge CI; rerun factory complete")
        errors = [] if args.worktrees_only else d.completion_errors(data)
        if not args.worktrees_only:
            for repo in data.get("integration", {}).get("repositories", {}):
                try:
                    d.confirm_integration(repo, data)
                except ValueError as exc:
                    errors.append(str(exc))
            for s in data["slices"]:
                if s.get("branch"):
                    if args.offline:
                        errors.append(
                            "cannot establish current merge evidence offline; use explicit --worktrees-only for cleanup"
                        )
                        break
                    try:
                        d.confirm_merge(s)
                    except ValueError as exc:
                        errors.append(f"{s['id']}: {exc}")
        if errors:
            raise ValueError("\n".join(errors))
        return
    if args.command == "start":
        expected = json.load(sys.stdin) if args.expect_record_stdin else data
        branch = f"{args.branch_prefix}/{d.spec}-{args.slice}"
        run("git", "check-ref-format", "--branch", branch)
        receipt = None
        if args.factory_attempt:
            if (not re.fullmatch(r"run-[a-zA-Z0-9_-]+", args.factory_attempt)
                    or not re.fullmatch(SLUG, args.slice) or not args.expect_record_stdin):
                raise ValueError("invalid factory start request")
            receipt = d.directory / ".factory-runs" / args.slice / args.factory_attempt / "start.json"
            if receipt.resolve() != receipt or not receipt.parent.is_dir():
                raise ValueError("invalid start receipt path")
            if receipt.exists():
                transaction = json.loads(receipt.read_text())
                if transaction["expected"] != expected:
                    raise ValueError("factory start receipt belongs to another plan")
                started = transaction["started"]
                if (started["delivery"] != registered_plan(expected, args.slice, branch)
                        or not re.fullmatch(r"[0-9a-f]{40}", started["base"])):
                    raise ValueError("invalid factory registration receipt")
                if data == started["delivery"]:
                    print(json.dumps(started))
                    return
                # The helper may have died between checkout and delivery registration.
                saved = next(s for s in started["delivery"]["slices"] if s["id"] == args.slice)
                _, wt = d.registered_worktree(saved["repo"])
                if data == expected and git(wt, "symbolic-ref", "--short", "HEAD") == saved["branch"]:
                    if (git(wt, "rev-parse", "HEAD") != started["base"]
                            or git(wt, "status", "--porcelain", "--untracked-files=all")):
                        raise ValueError("interrupted checkout changed; inspect the worktree")
                    d.validate(started["delivery"])
                    atomic_json(d.path, started["delivery"])
                    print(json.dumps(started))
                    return
        if expected != data:
            raise ValueError("delivery record changed since planning; preview the updated plan")
        s = next((s for s in data["slices"] if s["id"] == args.slice), None)
        if not s or s["status"] != "planned" or s.get("branch"):
            raise ValueError(
                "start requires a planned slice with branch=null; register existing branches explicitly in delivery.json"
            )
        if data.get("integration") and s["repo"] not in data["integration"]["repositories"]:
            raise ValueError(f"{s['repo']}: spec integration branch is not prepared; run factory complete first")
        if not data.get("integration"):
            print("warning: starting against the default branch; factory complete cannot adopt this run. "
                  "Use factory complete before starting slices for spec integration.", file=sys.stderr)
        if any(
            x["status"] not in {"merged", "verified"}
            for x in data["slices"]
            if x["id"] in s["depends_on"]
        ):
            raise ValueError("slice dependencies are not merged")
        ref, wt = d.registered_worktree(s["repo"])
        if git(wt, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("slice worktree is dirty")
        old = git(wt, "symbolic-ref", "--short", "HEAD")
        previous = next(
            (
                x
                for x in data["slices"]
                if x["repo"] == s["repo"] and x.get("branch") == old
            ),
            None,
        )
        if old != f"feature/{d.spec}" and previous is None:
            raise ValueError("current worktree branch is not registered")
        git(ref, "fetch", "origin", "--prune")
        base = d.target_ref(s["repo"])
        required = set(s["depends_on"])
        if previous:
            required.add(previous["id"])
        else:
            git(ref, "merge-base", "--is-ancestor", git(wt, "rev-parse", "HEAD"), base)
        # Factory verification covers the complete dependency chain.
        for dep in reversed(data["slices"]):
            if dep["id"] in required and (dep.get("merge_evidence") or dep.get("package_checks")):
                required.update(dep["depends_on"])
        by_id = {row["id"]: row for row in data["slices"]}
        fetched = {ref}
        for dep in data["slices"]:
            if dep["id"] not in required:
                continue
            if dep["status"] not in {"merged", "verified"}:
                raise ValueError(f"{dep['id']}: preceding slice has not merged")
            dep_ref, _ = d.paths(dep["repo"])
            if dep_ref not in fetched:
                git(dep_ref, "fetch", "origin", "--prune")
                fetched.add(dep_ref)
            proof = d.confirm_merge(dep, require_pr=bool(args.factory_attempt))
            if dep.get("merge_evidence") or dep.get("package_checks"):
                if dep["status"] != "verified":
                    raise ValueError(f"{dep['id']}: verify the predecessor before starting this slice")
                d.check_acceptance(dep, data["criteria"], proof["head"])
                package_evidence.require_reports(dep, by_id)
        refs = git(
            ref,
            "for-each-ref",
            "--format=%(refname)",
            "refs/heads/" + branch,
            "refs/remotes/origin/" + branch,
        )
        if refs:
            raise ValueError(f"branch collision: {branch}")
        baseline = git(ref, "rev-parse", base)
        data = registered_plan(data, s["id"], branch)
        d.validate(data)
        if receipt is not None:
            atomic_json(receipt, {"expected": expected, "started": {"base": baseline, "delivery": data}})
        git(wt, "checkout", "--no-track", "-b", branch, baseline)
        try:
            atomic_json(d.path, data)
        except Exception:
            # Roll back only the branch created here, before any implementation edits.
            git(wt, "checkout", old)
            git(ref, "branch", "-D", branch)
            raise
        if args.json:
            print(json.dumps({"base": baseline, "delivery": data}))
        else:
            print(f"started {s['id']} in {wt} on {branch} at {baseline}")
        return
    errors = d.completion_errors(data)
    report = {
        "spec": d.spec,
        "completion": "incomplete"
        if errors
        else "locally verified; merge state needs checking",
        "acceptance_gaps": errors,
        "integration": data.get("integration"),
        "repositories": [],
        "slices": [],
        "next_action": None,
        "freshness": "GitHub queried; local refs not fetched"
        if args.remote
        else "local only; remote state unverified",
    }
    for name in d.repos:
        row = {"repo": name}
        try:
            ref, wt = d.paths(name)
            row["worktree"] = "present" if wt.exists() else "removed or not prepared"
            if wt.exists():
                d.registered_worktree(name)
                row["branch"] = git(wt, "symbolic-ref", "--short", "HEAD")
                row["dirty"] = bool(git(wt, "status", "--porcelain", "--untracked-files=all"))
                known = row["branch"] == f"feature/{d.spec}" or any(
                    s.get("branch") == row["branch"] and s["repo"] == name
                    for s in data["slices"]
                )
                if not known:
                    row["warning"] = "unregistered branch"
        except ValueError as exc:
            row["warning"] = str(exc)
        report["repositories"].append(row)
    for s in data["slices"]:
        row = {
            k: s.get(k)
            for k in ("id", "repo", "status", "branch", "start_order", "pr", "note")
        }
        if args.remote and s.get("pr"):
            try:
                p = d.pr_state(s)
                row["remote"] = p["state"]
                row["url"] = p["url"]
                if (s["status"] in {"merged", "verified"}) != (p["state"] == "MERGED"):
                    row["warning"] = (
                        "recorded status differs from GitHub; reconcile delivery.json"
                    )
            except ValueError as exc:
                row["warning"] = str(exc)
        report["slices"].append(row)
    pending = [s for s in data["slices"] if s["status"] != "verified"]
    report["next_action"] = (
        f"{pending[0]['id']}: {pending[0].get('note') or pending[0]['status']}"
        if pending
        else "review and merge the final spec PRs, then rerun factory complete"
        if d.integration_errors(data)
        else "fill acceptance gaps"
        if errors
        else "check current merges, then close worktrees when authorized"
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{d.spec}: {report['completion']} ({report['freshness']})")
        for row in report["repositories"] + report["slices"]:
            print(" | ".join(f"{k}: {v}" for k, v in row.items() if v is not None))
        for error in errors:
            print("gap: " + error)
        print("next: " + report["next_action"])


def main():
    args = parser().parse_args()
    # Serializes helper mutations; direct edits should be made while helpers are idle.
    try:
        lock = nullcontext()
        if args.command in {"init", "prepare-integration", "start", "local-handoff", "record-pr", "record-draft", "recover-interrupt", "renew-review"}:
            directory = Delivery(args.project_map, args.spec).directory
            if (directory / ".delivery.lock").exists():
                raise ValueError("legacy delivery lock present; inspect the existing operation")
            lock = exclusive(directory)
        with lock:
            execute(args)
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        print(f"delivery: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # Helper modules must share exception types and inherited lock descriptors
    # with this entry point instead of loading a second copy as `delivery`.
    sys.modules["delivery"] = sys.modules[__name__]
    sys.exit(main())
