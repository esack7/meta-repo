"""Crash real runner processes at side-effect boundaries; simulate only GitHub and agents."""

import fcntl
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import time
import unittest

FactoryFixture = runpy.run_path(str(Path(__file__).with_name("test-factory.py")))["FactoryFixture"]

GH = '''#!/usr/bin/env python3
import json, os, signal, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
if args[:1] == ["api"] and args[1] != "graphql":
    path, = [arg for arg in args if arg.startswith("repos/owner/")]
    origin = Path(os.environ["FIXTURE_ORIGIN"]).with_name(path.split("/")[2] + ".git")
elif args[:2] == ["api", "graphql"]:
    assert "--paginate" not in args and "--slurp" not in args
    assert args[args.index("--hostname") + 1] == "github.example"
    node_id, = [arg[3:] for arg in args if arg.startswith("id=")]
    origin = Path(os.environ["FIXTURE_ORIGIN"]).with_name(node_id.split(":")[0] + ".git")
else:
    origin = Path(args[args.index("--repo") + 1])
assert origin.parent == Path(os.environ["FIXTURE_ORIGIN"]).parent
assert origin.name in {"a.git", "b.git"}
state = Path(os.environ["FAKE_PR"])
if origin.name == "b.git":
    state = state.with_name("pr-b.json")
log = state.with_suffix(".calls")
number = 17
if args[:2] == ["api", "graphql"]:
    number = int(node_id.split(":")[1]) if ":" in node_id else 17
elif args[0] == "api" and any(arg.startswith("branch=") for arg in args):
    branch, = [arg.removeprefix("branch=") for arg in args if arg.startswith("branch=")]
    if branch.startswith("spec/"):
        number = 18
    elif state.exists() and json.loads(state.read_text())["headRefName"] != branch:
        number = 19
elif args[0] == "pr" and args[1] in {"view", "edit", "ready", "comment"}:
    number = int(args[2])
elif args[0] == "pr" and args[1] in {"list", "create"}:
    branch = args[args.index("--head")+1]
    if branch.startswith("spec/"):
        number = 18
    elif state.exists() and json.loads(state.read_text())["headRefName"] != branch:
        number = 19
if number != 17:
    state = state.with_name(state.stem + "-" + str(number) + ".json")
with log.open("a") as f:
    print(json.dumps(args), file=f)
target = "https://github.example/owner/" + origin.stem

def remote_head(branch):
    return subprocess.check_output(["git", "--git-dir", origin, "rev-parse", "refs/heads/" + branch],
                                   text=True).strip()

comments_file = state.with_suffix(".comments")
comments = json.loads(comments_file.read_text()) if comments_file.exists() else []
viewer = os.environ.get("GH_VIEWER", "first-account")
if args[:2] == ["api", "graphql"] and any("expectedHeadOid:" in arg for arg in args):
    pr = json.loads(state.read_text())
    head = remote_head(pr["headRefName"])
    assert "head=" + head in args and not pr["isDraft"]
    if any("enqueuePullRequest" in arg for arg in args):
        assert os.environ.get("QUEUE")
        pr["queued"] = True
    else:
        assert "method=SQUASH" in args
        target = remote_head(pr["baseRefName"])
        if os.environ.get("UNREVIEWED_BEFORE_MERGE"):
            # Someone pushes an unrecorded commit to the target while the slice is merging.
            index = str(state.with_suffix(".index"))
            git_env = dict(os.environ, GIT_INDEX_FILE=index)
            subprocess.run(["git", "--git-dir", origin, "read-tree", target], check=True, env=git_env)
            blob = subprocess.check_output(["git", "--git-dir", origin, "hash-object", "-w", "--stdin"],
                                           input="not reviewed\\n", text=True).strip()
            subprocess.run(["git", "--git-dir", origin, "update-index", "--add", "--cacheinfo",
                            "100644," + blob + ",unreviewed.txt"], check=True, env=git_env)
            tree = subprocess.check_output(["git", "--git-dir", origin, "write-tree"], text=True, env=git_env).strip()
            target = subprocess.check_output(["git", "--git-dir", origin, "commit-tree", tree, "-p", target,
                                              "-m", "Unreviewed change"], text=True).strip()
        # Squash into a distinct integration commit with GitHub's merge result on the configured base.
        tree = subprocess.check_output(["git", "--git-dir", origin, "merge-tree", "--write-tree", target, head],
                                       text=True).splitlines()[0]
        commit = subprocess.check_output(["git", "--git-dir", origin, "commit-tree", tree,
                                          "-p", target, "-m", "Squash PR"], text=True).strip()
        pr.update(state="MERGED", headRefOid=head, mergeCommit={"oid": commit})
        subprocess.run(["git", "--git-dir", origin, "update-ref", "refs/heads/"+pr["baseRefName"], commit], check=True)
    state.write_text(json.dumps(pr))
    if os.environ.get("KILL_AFTER_MERGE"):
        os.kill(os.getppid(), signal.SIGKILL)
    print('{"data":{}}')
elif args[:2] == ["api", "graphql"] and any("mergeStateStatus" in arg for arg in args):
    pr = json.loads(state.read_text())
    if pr.get("queued") and os.environ.get("DRAIN_QUEUE"):
        head = remote_head(pr["headRefName"])
        subprocess.run(["git", "--git-dir", origin, "update-ref", "refs/heads/"+pr["baseRefName"], head], check=True)
        pr.update(state="MERGED", headRefOid=head, queued=False, mergeCommit={"oid": head})
        state.write_text(json.dumps(pr))
    pr.update(headRefOid=pr["headRefOid"] if pr["state"] == "MERGED" else remote_head(pr["headRefName"]), lastEditedAt=None,
              isMergeQueueEnabled=bool(os.environ.get("QUEUE")), isInMergeQueue=pr.get("queued", False),
              reviewDecision=os.environ.get("DECISION"), mergeStateStatus=os.environ.get("MERGE_STATE", "CLEAN"),
              repository=dict(nameWithOwner="owner/"+origin.stem, squashMergeAllowed=True, mergeCommitAllowed=True, rebaseMergeAllowed=True))
    print(json.dumps(dict(data=dict(node=pr))))
elif args[:1] == ["api"] and "graphql" not in args:
    pr = json.loads(state.read_text())
    head = remote_head(pr["headRefName"])
    assert "head_sha="+head in args and "event=pull_request" in args
    run_id = 2 if pr.get("edited") and not os.environ.get("OLD_RUN_ONLY") else 1
    row = dict(id=run_id, head_sha=head, event="pull_request", name="CI",
               pull_requests=[dict(number=pr["number"])], created_at="2099-01-01T00:00:00Z",
               status="completed", conclusion="success", html_url=target+"/actions/runs/"+str(run_id))
    if run_id == 2 and os.environ.get("FAIL_FINAL"):
        row["conclusion"] = "failure"
    if number == 18 and os.environ.get("FAIL_SPEC_FINAL"):
        row["conclusion"] = "failure"
    print(json.dumps(dict(workflow_runs=[row])))
elif args[:2] == ["run", "list"]:
    base = args[args.index("--branch")+1]
    head = args[args.index("--commit")+1]
    assert head == remote_head(base)
    assert args[args.index("--workflow")+1] == "main-build.yml"
    event = args[args.index("--event")+1]
    assert event == "push"
    row = dict(databaseId=93, attempt=1, headSha=head, headBranch=base, event=event,
               status="completed", conclusion="success", url=target+"/actions/runs/93")
    if os.environ.get("POST_MERGE") == "failure":
        row["conclusion"] = "failure"
    if os.environ.get("POST_MERGE") == "wrong-head":
        row["headSha"] = "0" * 40
    if os.environ.get("POST_MERGE") == "advance":
        commit = subprocess.check_output(["git", "--git-dir", origin, "commit-tree", head+"^{tree}",
                                          "-p", head, "-m", "Advance base"], text=True).strip()
        subprocess.run(["git", "--git-dir", origin, "update-ref", "refs/heads/"+base, commit], check=True)
    print(json.dumps([row]))
elif args[:2] == ["run", "view"]:
    print(json.dumps(dict(jobs=[dict(name="required", conclusion="success")])))
elif args[:2] == ["pr", "edit"]:
    assert args[args.index("--body-file")+1] == "-"
    pr = json.loads(state.read_text())
    pr.update(body=sys.stdin.read(), edited=True)
    state.write_text(json.dumps(pr))
elif args[:2] == ["api", "graphql"]:
    last_page = "endCursor=next-page" in args
    assert last_page or not any(arg.startswith("endCursor=") for arg in args)
    page = dict(nodes=comments if last_page else [],
                pageInfo=dict(hasNextPage=not last_page, endCursor=None if last_page else "next-page"))
    if os.environ.get("DRIFT") == "comment":
        state.with_suffix(".head-changed").touch()
    print(json.dumps(dict(data=dict(viewer=dict(login=viewer), node=dict(comments=page)))))
elif args[:2] == ["pr", "comment"]:
    pr = json.loads(state.read_text())
    assert not pr["isDraft"] and args[2] == str(pr["number"]) and args[args.index("--body-file")+1] == "-"
    if os.environ.get("COMMENT_FORBIDDEN"):
        sys.exit("GitHub refused the comment (HTTP 403)")
    body = sys.stdin.read()
    assert len(body.encode()) <= 65536
    url = target + "/pull/" + str(pr["number"]) + "#issuecomment-" + str(len(comments)+1)
    comments.append(dict(body=body, author=dict(login=viewer), url=url))
    comments_file.write_text(json.dumps(comments))
    if os.environ.get("KILL_AFTER_COMMENT"):
        os.kill(os.getppid(), signal.SIGKILL)
    print(url)
elif args[:2] == ["pr", "list"]:
    print("[" + state.read_text() + "]" if state.exists() else "[]")
elif args[:2] == ["pr", "view"]:
    assert state.exists() and args[2] == str(number)
    pr = json.loads(state.read_text())
    pr["id"] = origin.stem if number == 17 else origin.stem + ":" + str(number)
    if pr["state"] != "MERGED":
        pr["headRefOid"] = remote_head(pr["headRefName"])
    if state.with_suffix(".head-changed").exists():
        pr["headRefOid"] = "0" * 40
    lag = state.with_suffix(".lag")
    if lag.exists():
        lag.unlink()
        pr["isDraft"] = True
    if "statusCheckRollup" in args[args.index("--json") + 1]:
        outcome = os.environ.get("CI_RESULT", "SUCCESS") if origin.name == "a.git" else "SUCCESS"
        pr["statusCheckRollup"] = [dict(__typename="CheckRun", name="required", workflowName="CI",
            status="COMPLETED", conclusion=outcome)] if outcome != "missing" else []
        if os.environ.get("OPTIONAL_PENDING"):
            pr["statusCheckRollup"].append(dict(__typename="CheckRun", name="scan",
                workflowName="scan", status="IN_PROGRESS"))
        if os.environ.get("DUPLICATE_CHECK"):
            pr["statusCheckRollup"].insert(0, dict(pr["statusCheckRollup"][0], conclusion="FAILURE"))
            pr["statusCheckRollup"].append(dict(__typename="CheckRun", name="external", workflowName=None,
                status="COMPLETED", conclusion="SUCCESS"))
        if os.environ.get("DRIFT") == "second":
            marker = state.with_suffix(".observed")
            if marker.exists():
                pr["headRefOid"] = "0" * 40
            marker.touch()
    print(json.dumps(pr))
elif args[:2] == ["pr", "ready"]:
    pr = json.loads(state.read_text())
    assert args[2] == str(pr["number"]) and pr["isDraft"]
    pr["isDraft"] = False
    state.write_text(json.dumps(pr))
    if os.environ.get("DELAY_READY_READ"):
        state.with_suffix(".lag").touch()
    if os.environ.get("KILL_AFTER_READY"):
        os.kill(os.getppid(), signal.SIGKILL)

elif args[:2] == ["pr", "create"]:
    assert not state.exists() or json.loads(state.read_text())["state"] == "CLOSED"
    branch = args[args.index("--head")+1]
    final = branch.startswith("spec/")
    assert ("--draft" in args) != final
    title = "feat(example): integrate specification" if final else "feat(example): implement " + branch.rsplit("-", 1)[1]
    assert args[args.index("--title")+1] == os.environ.get("EXPECT_TITLE", title)
    body = Path(args[args.index("--body-file")+1]).read_text()
    assert ("Human validation before merging" if final else "Reviewed commit:") in body
    if not final:
        assert "Create greeting.txt" in body
    base = args[args.index("--base")+1]
    head = remote_head(branch)
    state.write_text(json.dumps(dict(id=origin.stem if number == 17 else origin.stem+":"+str(number),
        number=number, url=target+"/pull/"+str(number), state="OPEN",
        isDraft=not final, body=body, isCrossRepository=False, headRefOid=head, headRefName=branch, baseRefName=base)))
    if os.environ.get("KILL_AFTER_CREATE") or (final and os.environ.get("KILL_AFTER_FINAL_CREATE")):
        os.kill(os.getppid(), signal.SIGKILL)
    print(target+"/pull/17")
else:
    sys.exit("unexpected gh command")
'''

GIT = '''#!/usr/bin/env python3
import os, signal, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
rc = subprocess.run([os.environ["REAL_GIT"], *args]).returncode
marker = Path(os.environ["KILL_ONCE"])
if rc == 0 and marker.exists():
    action = marker.read_text()
    if action in args and (action != "checkout" or "-b" in args):
        marker.unlink()
        pid = int(os.environ["FIXTURE_RUNNER_PID"]) if action == "commit" else os.getppid()
        os.kill(pid, signal.SIGKILL)
sys.exit(rc)
'''


class RecoveryTests(FactoryFixture):
    def setUp(self):
        super().setUp()
        self.scripted()
        self.bin = self.base / "bin"
        self.pr = self.base / "pr.json"
        self.env.update(FAKE_PR=str(self.pr), FIXTURE_ORIGIN=str(self.base / "a.git"))
        self.shim("gh", GH)
        cfg = json.loads(self.cfg_path.read_text())
        cfg["post_merge_workflows"].update({r: {"workflow": "main-build.yml", "event": "push"} for r in ("a", "b")})
        cfg["ready_checks"]["a"] = ["CI / required"]
        self.cfg_path.write_text(json.dumps(cfg))

    def shim(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def crash_git(self, action):
        self.env["REAL_GIT"] = shutil.which("git")
        marker = self.base / "kill-once"
        marker.write_text(action)
        self.env["KILL_ONCE"] = str(marker)
        self.shim("git", GIT)

    def journal(self):
        path, = self.directory.glob(".factory-runs/first/run-*/journal.json")
        return json.loads(path.read_text())

    def start_run(self, *options, ok=True):
        binary = Path(__file__).resolve().parents[1] / "bin/factory"
        return self.call("sh", "-c", 'export FIXTURE_RUNNER_PID=$$; exec "$@"', "sh", binary,
                         "run", "example", "--slice", "first", *options, ok=ok, cwd=self.root)

    def final_pr(self, repo="a"):
        return self.pr.with_name("pr-18.json" if repo == "a" else "pr-b-18.json")

    def human_merge(self, repo="a", delete_branch=False, method="squash"):
        state = self.final_pr(repo)
        pr = json.loads(state.read_text())
        origin = self.base / (repo + ".git")
        head = self.git(origin, "rev-parse", "refs/heads/" + pr["headRefName"])
        parent = self.git(origin, "rev-parse", "refs/heads/" + pr["baseRefName"])
        parents = ["-p", parent, "-p", head] if method == "merge" else ["-p", parent]
        commit = self.git(origin, "commit-tree", head + "^{tree}", *parents, "-m", "Human integrates spec")
        self.git(origin, "update-ref", "refs/heads/" + pr["baseRefName"], commit)
        self.git(origin, "update-ref", f"refs/pull/{pr['number']}/head", head)
        pr.update(state="MERGED", headRefOid=head, mergeCommit={"oid": commit})
        state.write_text(json.dumps(pr))
        if delete_branch:
            self.git(origin, "update-ref", "-d", "refs/heads/" + pr["headRefName"])
        return commit

    def update_spec_from_default(self, repo="a"):
        seed = self.seeds[repo]
        self.git(seed, "checkout", "main")
        (seed / "upstream.txt").write_text(self.git(seed, "rev-parse", "HEAD"))
        self.git(seed, "add", "upstream.txt")
        self.git(seed, "commit", "-m", "Independent default branch change")
        self.git(seed, "push", "origin", "main")
        self.git(seed, "fetch", "origin", "spec/example/main")
        self.git(seed, "checkout", "-B", "update-spec", "FETCH_HEAD")
        self.git(seed, "merge", "--no-edit", "main")
        head = self.git(seed, "rev-parse", "HEAD")
        self.git(seed, "push", "origin", "HEAD:refs/heads/spec/example/main")
        return head

    def resolve_default_branch_conflict(self):
        seed = self.seeds["a"]
        self.git(seed, "checkout", "main")
        (seed / "greeting.txt").write_text("upstream greeting")
        self.git(seed, "add", "greeting.txt")
        self.git(seed, "commit", "-m", "Add competing default greeting")
        self.git(seed, "push", "origin", "main")
        self.git(seed, "fetch", "origin", "spec/example/main")
        self.git(seed, "checkout", "-B", "resolve-spec", "FETCH_HEAD")
        output = self.call("git", "-C", seed, "merge", "--no-edit", "main", ok=False)
        self.assertIn("CONFLICT", output)
        (seed / "greeting.txt").write_text("hello!")
        (seed / "human-resolution-note.txt").write_text("Human-owned resolution content")
        self.git(seed, "add", "greeting.txt", "human-resolution-note.txt")
        self.git(seed, "commit", "--no-edit")
        head = self.git(seed, "rev-parse", "HEAD")
        self.git(seed, "push", "origin", "HEAD:refs/heads/spec/example/main")
        return head

    def test_complete_resumes_after_merge_and_closes_dependent_spec(self):
        self.data["slices"].append(dict(self.slice("second", "b", ["first"]),
                                       factory_checks=self.data["slices"][0]["factory_checks"]))
        self.save()
        cfg = json.loads(self.cfg_path.read_text())
        cfg["repo_checks"]["b"] = []
        cfg["ready_checks"]["b"] = ["CI / required"]
        self.cfg_path.write_text(json.dumps(cfg))
        self.env["KILL_AFTER_MERGE"] = "1"
        self.factory("complete", ok=False)
        self.reload()
        self.assertEqual(json.loads(self.pr.read_text())["state"], "MERGED")
        self.assertEqual([s["status"] for s in self.data["slices"]], ["review", "planned"])
        del self.env["KILL_AFTER_MERGE"]
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.reload()
        self.assertEqual([s["status"] for s in self.data["slices"]], ["verified", "verified"])
        for repo in ("a", "b"):
            self.assertTrue(self.wt(repo).is_dir())
            self.human_merge(repo)
        self.assertIn("Closed spec example", self.factory("complete"))
        for s in self.data["slices"]:
            self.assertFalse(self.wt(s["repo"]).exists())
            self.assertEqual(self.git(self.ref(s["repo"]), "rev-parse", s["branch"]), s["merge_evidence"]["head"])
        self.assertIn("Closed spec example", self.factory("complete"))
        calls = self.pr.with_suffix(".calls").read_text()
        self.assertEqual(calls.count("mergePullRequest(input:"), 1)
        self.assertNotIn('["pr", "edit"', calls)
        for row in self.data["slices"]:
            self.assertNotEqual(row["merge_evidence"]["head"], row["merge_evidence"]["commit"])

    def test_complete_waits_for_final_ci_and_review_then_resumes_queue(self):
        self.engine("prepare-integration")
        self.start_run("--ready-pr")
        cfg = json.loads(self.cfg_path.read_text())
        cfg["timeout_seconds"] = 1
        self.cfg_path.write_text(json.dumps(cfg))
        self.env["OLD_RUN_ONLY"] = "1"
        self.assertIn("still waiting for CI / required", self.factory("complete", ok=False))
        del self.env["OLD_RUN_ONLY"]
        self.env["FAIL_FINAL"] = "1"
        self.assertIn("failure on", self.factory("complete", ok=False))
        del self.env["FAIL_FINAL"]
        self.env["DECISION"] = "REVIEW_REQUIRED"
        self.assertIn("REVIEW_REQUIRED", self.factory("complete", ok=False))
        self.assertNotIn("mergePullRequest(input:", self.pr.with_suffix(".calls").read_text())
        del self.env["DECISION"]
        self.env.update(MERGE_STATE="UNSTABLE", OPTIONAL_PENDING="1")
        self.assertIn("remaining PR checks", self.factory("complete", ok=False))
        del self.env["MERGE_STATE"]
        del self.env["OPTIONAL_PENDING"]
        self.env["QUEUE"] = "1"
        self.assertIn("still waiting for the merge queue", self.factory("complete", ok=False))
        self.assertTrue(self.wt().is_dir())
        self.env["DRAIN_QUEUE"] = "1"
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("enqueuePullRequest(input:"), 1)

    def test_complete_requires_green_integrated_build_before_cleanup(self):
        self.env["POST_MERGE"] = "failure"
        self.assertIn("post-merge CI finished with failure", self.factory("complete", ok=False))
        self.reload()
        self.assertEqual(self.data["slices"][0]["status"], "verified")
        cfg = json.loads(self.cfg_path.read_text())
        cfg["timeout_seconds"] = 1
        self.cfg_path.write_text(json.dumps(cfg))
        self.env["POST_MERGE"] = "wrong-head"
        self.assertIn("still waiting for push run", self.factory("complete", ok=False))
        self.env["POST_MERGE"] = "advance"
        self.reload()
        spec_head = self.data["slices"][0]["merge_evidence"]["commit"]
        self.assertIn("spec branch changed after integration CI", self.factory("complete", ok=False))
        self.assertTrue(self.wt().is_dir())
        self.git(self.base / "a.git", "update-ref", "refs/heads/spec/example/main", spec_head)
        del self.env["POST_MERGE"]
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))
        receipt = json.loads((self.directory / ".factory-runs/.complete.json").read_text())
        self.assertEqual(receipt["post_merge_builds"]["a"]["headSha"], self.git(self.ref(), "rev-parse", "origin/main"))
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)

    def test_complete_reviews_clean_advanced_head(self):
        self.engine("prepare-integration")
        self.start_run("--ready-pr")
        original_base = self.journal()["base"]
        # Advance main independently, then update the PR with that integration.
        seed = self.seeds["a"]
        (seed / "unrelated.txt").write_text("other work")
        self.git(seed, "add", "unrelated.txt")
        self.git(seed, "commit", "-m", "Unrelated main change")
        self.git(seed, "push", "origin", "main")
        integrated_base = self.git(seed, "rev-parse", "HEAD")
        pr = json.loads(self.pr.read_text())
        branch = pr["headRefName"]
        self.git(seed, "fetch", "origin", branch)
        self.git(seed, "checkout", "-b", branch, "FETCH_HEAD")
        (seed / "README.md").write_text("Explain greeting format.")
        self.git(seed, "commit", "-am", "Document greeting")
        self.git(seed, "merge", "--no-edit", "main")
        self.git(seed, "push", "origin", branch)
        head = self.git(seed, "rev-parse", "HEAD")
        self.crash_git("merge")
        self.factory("complete", ok=False)
        self.assertEqual(self.journal()["phase"], "renew-review")
        self.reload()
        # Simulate an independent delivery edit between the crash and recovery.
        self.data["slices"].append(self.slice("other", "a"))
        self.save()
        self.factory("resume", "--slice", "first", "--ready-pr")
        self.assertNotEqual(integrated_base, original_base)
        self.assertEqual(self.journal()["base"], original_base)
        self.reload()
        self.data["slices"].pop()
        self.save()
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))
        self.assertEqual(self.journal()["approval"]["head"], head)
        self.assertEqual(len(json.loads(self.pr.with_suffix(".comments").read_text())), 2)
        self.assertIn(f"Reviewed commit: `{head}`", json.loads(self.pr.read_text())["body"])

    def test_complete_reports_dirty_cleanup_and_retries_without_merging_again(self):
        # The spec selected a second repository with no slices. Its worktree
        # participates in the normal two-phase close preflight.
        user_file = self.wt("b") / "manual-notes"
        user_file.write_text("retain this work")
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.human_merge()
        self.assertIn("working tree is not clean", self.factory("complete", ok=False))
        self.reload()
        self.assertEqual(self.data["slices"][0]["status"], "verified")
        self.assertTrue(self.wt("a").is_dir())
        self.assertEqual(user_file.read_text(), "retain this work")
        user_file.unlink()
        self.assertIn("Closed spec example", self.factory("complete"))
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)

    def test_complete_accepts_omitted_optional_keys_and_rejects_bad_profile(self):
        del self.data["slices"][0]["branch"]
        del self.data["slices"][0]["pr"]
        self.save()
        self.assertIn("unknown profile", self.factory("complete", "--profile", "mixd", ok=False))
        self.assertFalse((self.directory / ".factory-runs/.complete.json").exists())
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))

    def test_spec_handoff_leaves_main_unchanged_and_reuses_final_pr(self):
        main = self.git(self.ref(), "rev-parse", "origin/main")
        (self.directory / "validation.md").write_text("Try the greeting and verify exactly hello!.")
        self.factory("complete")
        self.assertEqual(self.git(self.base / "a.git", "rev-parse", "main"), main)
        self.assertTrue(self.wt().is_dir())
        final = json.loads(self.final_pr().read_text())
        self.assertEqual((final["baseRefName"], final["headRefName"], final["state"], final["isDraft"]),
                         ("main", "spec/example/main", "OPEN", False))
        self.assertEqual(json.loads(self.pr.read_text())["baseRefName"], "spec/example/main")
        for text in ("Human validation before merging", "git switch --detach", "Try the greeting", "PR #17"):
            self.assertIn(text, final["body"])
        self.assertIn("awaits human", self.factory("verify", "--json", ok=False))
        self.assertIn("delivery is incomplete", self.helper("close-spec", "example", ok=False))
        calls = self.pr.with_suffix(".calls").read_text()
        self.factory("complete")
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count('["pr", "create"'), calls.count('["pr", "create"'))
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)
        self.human_merge(delete_branch=True)
        self.git(self.ref(), "fetch", "origin", "--prune")
        self.assertIn("Closed spec example", self.factory("complete"))
        self.assertFalse(self.wt().exists())

    def test_second_slice_starts_from_the_integrated_spec_tip(self):
        self.data["slices"].append(dict(self.slice("second", "a", ["first"]),
                                       factory_checks=self.data["slices"][0]["factory_checks"]))
        self.save()
        builder = self.bin / "codex"
        builder.write_text(builder.read_text().replace('if builder:\n',
            'if builder:\n    Path("round-marker.txt").write_text("second" if \'"slice": "second"\' in prompt else "first")\n', 1))
        main = self.git(self.ref(), "rev-parse", "origin/main")
        self.factory("complete")
        self.reload()
        first, second = self.data["slices"]
        journal, = self.directory.glob(".factory-runs/second/run-*/journal.json")
        self.assertEqual(json.loads(journal.read_text())["base"], first["merge_evidence"]["commit"])
        self.assertEqual(second["merge_evidence"]["base"], "spec/example/main")
        self.assertEqual(self.git(self.base / "a.git", "rev-parse", "main"), main)
        self.assertTrue(all(s["status"] == "verified" for s in self.data["slices"]))

    def test_final_pr_creation_response_loss_is_recoverable(self):
        self.env["KILL_AFTER_FINAL_CREATE"] = "1"
        self.factory("complete", ok=False)
        self.assertTrue(self.final_pr().exists())
        del self.env["KILL_AFTER_FINAL_CREATE"]
        self.factory("complete")
        self.reload()
        self.assertEqual(self.data["integration"]["repositories"]["a"]["pr"], 18)
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count('["pr", "create"'), 2)

    def test_final_pr_ci_failure_keeps_human_handoff_unfinished(self):
        self.env["FAIL_SPEC_FINAL"] = "1"
        self.assertIn("failure on", self.factory("complete", ok=False))
        self.assertEqual(json.loads(self.final_pr().read_text())["state"], "OPEN")
        self.assertTrue(self.wt().is_dir())
        del self.env["FAIL_SPEC_FINAL"]
        self.factory("complete")
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)
        self.human_merge()
        self.env["POST_MERGE"] = "failure"
        self.assertIn("post-merge CI finished with failure", self.factory("complete", ok=False))
        self.assertTrue(self.wt().is_dir())
        del self.env["POST_MERGE"]
        self.assertIn("Closed spec example", self.factory("complete"))

    def test_spec_branch_collision_and_legacy_run_require_inspection(self):
        self.git(self.ref(), "push", "origin", "HEAD:refs/heads/spec/example/main")
        before = self.state_path.read_bytes()
        self.assertIn("without an ownership record", self.factory("complete", ok=False))
        self.assertEqual(self.state_path.read_bytes(), before)
        self.git(self.base / "a.git", "update-ref", "-d", "refs/heads/spec/example/main")
        self.start_run("--ready-pr")
        self.assertIn("explicit migration is required", self.factory("complete", ok=False))
        self.assertEqual(json.loads(self.pr.read_text())["baseRefName"], "main")

    def test_integration_branch_creation_is_resumable_and_drift_is_rejected(self):
        self.crash_git("push")
        self.factory("complete", ok=False)
        self.reload()
        self.assertIn("integration", self.data)
        self.assertEqual(self.data["slices"][0]["status"], "planned")
        self.factory("complete")
        origin = self.base / "a.git"
        head = self.git(origin, "rev-parse", "spec/example/main")
        extra = self.git(origin, "commit-tree", head+"^{tree}", "-p", head, "-m", "unreviewed change")
        self.git(origin, "update-ref", "refs/heads/spec/example/main", extra)
        self.assertIn("only merges from the configured default", self.factory("complete", ok=False))

    def test_unreviewed_commit_before_slice_merge_blocks_final_pr(self):
        self.env["UNREVIEWED_BEFORE_MERGE"] = "1"
        output = self.factory("complete", ok=False)
        self.assertIn("contains changes outside the reviewed slices", output)
        self.assertNotIn("Final PRs await human review", output)
        self.assertFalse(self.final_pr().exists())
        origin = self.base / "a.git"
        self.assertIn("unreviewed.txt", self.git(origin, "ls-tree", "--name-only", "spec/example/main"))
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)
        del self.env["UNREVIEWED_BEFORE_MERGE"]
        self.assertIn("contains changes outside the reviewed slices", self.factory("complete", ok=False))
        self.assertFalse(self.final_pr().exists())

    def test_configured_default_branch_is_used_for_final_pr(self):
        for repo in self.seeds:
            self.git(self.ref(repo), "push", "origin", "HEAD:refs/heads/trunk")
        self.map.write_text(self.map.read_text().replace("default_branch: main", "default_branch: trunk"))
        self.factory("complete")
        self.assertEqual(json.loads(self.final_pr().read_text())["baseRefName"], "trunk")
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))

    def test_final_description_preserves_human_text_and_requires_new_ci(self):
        self.factory("complete")
        final = json.loads(self.final_pr().read_text())
        final["body"] += "\n\nHuman testing notes."
        self.final_pr().write_text(json.dumps(final))
        (self.directory / "validation.md").write_text("Check the updated validation instructions.")
        cfg = json.loads(self.cfg_path.read_text())
        cfg["timeout_seconds"] = 1
        self.cfg_path.write_text(json.dumps(cfg))
        self.env["OLD_RUN_ONLY"] = "1"
        self.assertIn("still waiting for CI / required", self.factory("complete", ok=False))
        self.assertIn("Human testing notes.", json.loads(self.final_pr().read_text())["body"])
        del self.env["OLD_RUN_ONLY"]
        self.factory("complete")
        body = json.loads(self.final_pr().read_text())["body"]
        self.assertEqual(body.count("<!-- factory-spec -->"), 1)
        self.assertIn("updated validation instructions", body)
        self.assertEqual(self.pr.with_suffix(".calls").read_text().count("mergePullRequest(input:"), 1)

    def test_wrong_final_pr_base_or_head_blocks_close(self):
        self.factory("complete")
        final = json.loads(self.final_pr().read_text())
        final["baseRefName"] = "other"
        self.final_pr().write_text(json.dumps(final))
        self.assertIn("mismatch", self.factory("complete", ok=False))
        self.assertTrue(self.wt().is_dir())
        final["baseRefName"] = "main"
        self.final_pr().write_text(json.dumps(final))
        self.human_merge()
        final = json.loads(self.final_pr().read_text())
        final["headRefOid"] = "0" * 40
        self.final_pr().write_text(json.dumps(final))
        self.assertIn("head differs", self.factory("complete", ok=False))

    def test_missing_integration_workflow_run_reports_dispatch_instructions(self):
        cfg = json.loads(self.cfg_path.read_text())
        cfg["integration_workflows"] = {"a": {"workflow": "integration.yml", "event": "workflow_dispatch"}}
        self.cfg_path.write_text(json.dumps(cfg))
        gh = self.bin / "gh"
        gh.write_text(gh.read_text().replace('assert args[args.index("--workflow")+1] == "main-build.yml"',
            'if args[args.index("--workflow")+1] == "integration.yml":\n        print("[]"); sys.exit(0)'))
        self.assertIn("Run integration.yml on a/spec/example/main", self.factory("complete", ok=False))
        self.assertFalse(self.final_pr().exists())
        self.assertTrue(self.wt().exists())

    def test_human_default_branch_update_can_merge_and_close_after_source_pruning(self):
        self.factory("complete")
        self.reload()
        reviewed = self.data["integration"]["repositories"]["a"]["head"]
        actual = self.update_spec_from_default()
        self.assertNotEqual(reviewed, actual)
        self.human_merge(delete_branch=True)
        self.git(self.ref(), "fetch", "origin", "--prune")
        self.assertIn("Closed spec example", self.factory("complete"))
        self.reload()
        receipt = self.data["integration"]["repositories"]["a"]
        self.assertEqual(receipt["head"], reviewed)
        self.assertEqual(receipt["merge_evidence"]["head"], actual)
        self.assertEqual(receipt["merge_evidence"]["reviewed_head"], reviewed)

    def test_open_final_pr_default_update_gets_fresh_ci_and_description(self):
        self.factory("complete")
        actual = self.update_spec_from_default()
        self.env["POST_MERGE"] = "failure"
        self.assertIn("post-merge CI finished with failure", self.factory("complete", ok=False))
        self.assertNotIn(actual, json.loads(self.final_pr().read_text())["body"])
        del self.env["POST_MERGE"]
        self.assertIn("Final PRs await human review", self.factory("complete"))
        self.reload()
        receipt = self.data["integration"]["repositories"]["a"]
        self.assertEqual(receipt["ci"]["headSha"], actual)
        self.assertIn(actual, json.loads(self.final_pr().read_text())["body"])
        self.human_merge()
        self.assertIn("Closed spec example", self.factory("complete"))

    def test_human_new_edits_are_rejected_even_after_final_merge(self):
        self.factory("complete")
        origin = self.base / "a.git"
        head = self.git(origin, "rev-parse", "spec/example/main")
        extra = self.git(origin, "commit-tree", head + "^{tree}", "-p", head, "-m", "New unreviewed edit")
        self.git(origin, "update-ref", "refs/heads/spec/example/main", extra)
        self.human_merge(method="merge")
        self.assertIn("only merges from the configured default", self.factory("complete", ok=False))
        self.assertTrue(self.wt().exists())

    def test_merging_an_unrelated_branch_is_not_a_default_branch_update(self):
        self.factory("complete")
        origin = self.base / "a.git"
        head = self.git(origin, "rev-parse", "spec/example/main")
        base = self.git(origin, "rev-parse", "main")
        unrelated = self.git(origin, "commit-tree", head + "^{tree}", "-p", base, "-m", "Unreviewed side branch")
        extra = self.git(origin, "commit-tree", head + "^{tree}", "-p", head, "-p", unrelated, "-m", "Wrong merge")
        self.git(origin, "update-ref", "refs/heads/spec/example/main", extra)
        self.human_merge(method="merge")
        self.assertIn("only merges from the configured default", self.factory("complete", ok=False))
        self.assertTrue(self.wt().exists())

    def test_clean_merge_with_hidden_tree_edits_is_rejected(self):
        self.factory("complete")
        clean = self.update_spec_from_default()
        seed = self.seeds["a"]
        (seed / "unreviewed.txt").write_text("not part of the clean merge")
        self.git(seed, "add", "unreviewed.txt")
        tree = self.git(seed, "write-tree")
        default = self.git(seed, "rev-parse", "main")
        malicious = self.git(seed, "commit-tree", tree, "-p", clean, "-p", default, "-m", "Hide edits in merge")
        self.git(seed, "push", "origin", malicious + ":refs/heads/spec/example/main")
        self.assertIn("beyond Git's clean merge tree", self.factory("complete", ok=False))
        self.human_merge(method="merge")
        self.assertIn("beyond Git's clean merge tree", self.factory("complete", ok=False))
        self.assertTrue(self.wt().is_dir())

    def test_conflict_resolutions_are_visible_in_handoff_and_merge_evidence(self):
        self.factory("complete")
        actual = self.resolve_default_branch_conflict()
        self.factory("complete")
        self.reload()
        receipt = self.data["integration"]["repositories"]["a"]
        self.assertEqual(receipt["current_head"], actual)
        self.assertEqual(receipt["ci"]["headSha"], actual)
        self.assertEqual(receipt["human_resolutions"], [actual])
        body = json.loads(self.final_pr().read_text())["body"]
        self.assertIn("Human-reviewed conflict resolutions", body)
        self.assertIn("full contents require human review", body)
        self.assertIn(actual, body)
        status = self.factory("status", "--remote")
        self.assertIn("current head: " + actual, status)
        self.assertIn("Human-reviewed conflict resolutions: " + actual, status)
        self.human_merge(delete_branch=True)
        self.git(self.ref(), "fetch", "origin", "--prune")
        self.assertIn("Closed spec example", self.factory("complete"))
        self.reload()
        self.assertEqual(self.data["integration"]["repositories"]["a"]["merge_evidence"]["human_resolutions"], [actual])

    def test_conflict_resolutions_merged_before_refresh_are_still_attributed(self):
        self.factory("complete")
        actual = self.resolve_default_branch_conflict()
        self.human_merge(delete_branch=True)
        self.git(self.ref(), "fetch", "origin", "--prune")
        output = self.factory("complete")
        self.assertIn("Closed spec example", output)
        self.assertIn("Human-reviewed conflict resolutions: " + actual, output)
        self.reload()
        receipt = self.data["integration"]["repositories"]["a"]
        self.assertEqual(receipt["current_head"], actual)
        self.assertEqual(receipt["merge_evidence"]["human_resolutions"], [actual])

    def test_fetching_base_invalidates_cached_pr_state(self):
        from unittest.mock import patch
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "factory"))
        from delivery import Delivery
        from spec_delivery import fetch_base
        self.engine("prepare-integration")
        self.start_run("--ready-pr")
        self.reload()
        d = Delivery(self.map, "example")
        with patch.dict(os.environ, self.env, clear=True):
            fetch_base(d, "a")
            self.assertEqual(d.pr_state(self.data["slices"][0])["state"], "OPEN")
            pr = json.loads(self.pr.read_text())
            pr["state"] = "CLOSED"
            self.pr.write_text(json.dumps(pr))
            fetch_base(d, "a")
            self.assertEqual(d.pr_state(self.data["slices"][0])["state"], "CLOSED")

    def test_merge_tree_errors_do_not_become_human_resolutions(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from delivery import merge_tree
        for code, output in ((1, "not a tree\n"), (129, "")):
            result = SimpleNamespace(returncode=code, stdout=output, stderr="unsupported merge-tree mode")
            with self.subTest(code=code), patch("delivery.subprocess.run", return_value=result):
                with self.assertRaisesRegex(ValueError, "cannot verify the default-branch merge tree"):
                    merge_tree(self.ref(), "a" * 40, "b" * 40)

    def test_adding_first_slice_in_selected_repository_is_recoverable(self):
        self.engine("prepare-integration")
        self.reload()
        before = self.data["integration"]["repositories"]["a"]
        self.data["slices"].append(dict(self.slice("second", "b", ["first"]),
                                       factory_checks=self.data["slices"][0]["factory_checks"]))
        self.save()
        self.assertIn("spec integration branch is not prepared", self.engine("status", "--json"))
        preview = json.loads(self.factory("plan", "--slice", "second", "--json"))
        self.assertEqual(preview["base_branch"], "spec/example/main")
        self.assertIn("spec integration branch", " ".join(preview["blockers"]))
        self.engine("prepare-integration")
        self.reload()
        self.assertEqual(self.data["integration"]["repositories"]["a"], before)
        self.assertEqual(set(self.data["integration"]["repositories"]), {"a", "b"})
        self.assertEqual(self.git(self.ref("b"), "rev-parse", "origin/main"),
                         self.git(self.ref("b"), "rev-parse", "origin/spec/example/main"))

    def test_receipt_updates_do_not_invalidate_slice_routing(self):
        self.engine("prepare-integration")
        self.start_run("--local-only")
        self.reload()
        self.data["integration"]["repositories"]["a"]["ci"] = {"note": "Receipt metadata"}
        self.save()
        self.factory("resume", "--slice", "first", "--local-only")
        self.reload()
        self.data["integration"]["repositories"]["a"]["base_commit"] = "0" * 40
        self.save()
        self.assertIn("integration target changed", self.factory("resume", "--slice", "first", "--local-only", ok=False))

    def test_default_targeted_run_warns_before_starting(self):
        preview = json.loads(self.factory("plan", "--json"))
        self.assertIn("cannot adopt", " ".join(preview["warnings"]))
        self.assertIn("use factory complete before starting", self.start_run("--local-only").lower())

    def test_reconcile_reuses_each_pr_observation(self):
        self.factory("complete")
        log = self.pr.with_suffix(".calls")
        before = len(log.read_text().splitlines())
        self.factory("verify", "--json", ok=False)
        calls = [json.loads(line) for line in log.read_text().splitlines()[before:]]
        views = [args[2] for args in calls if args[:2] == ["pr", "view"]]
        self.assertEqual(sorted(views), ["17", "18"])

    def test_interrupted_unregistered_checkout(self):
        self.crash_git("checkout")
        self.start_run("--draft-pr", ok=False)
        self.reload()
        self.assertEqual(self.data["slices"][0]["status"], "planned")
        branch = self.git(self.wt(), "branch", "--show-current")
        self.assertEqual(branch, "codex/example-first")
        self.factory("resume", "--local-only")
        self.reload()
        self.assertEqual(self.data["slices"][0]["branch"], branch)
        self.assertEqual(self.data["slices"][0]["start_order"], 1)
        self.assertEqual(self.journal()["phase"], "local")
        self.assertFalse(self.pr.with_suffix(".calls").exists())

    def test_interrupted_commit_is_reused(self):
        hooks = self.base / "hooks"
        hooks.mkdir()
        for name, script in {"pre-commit": "echo formatted > formatted.txt\ngit add formatted.txt",
                             "commit-msg": """printf '\\nChange-Id: fixture\\n' >> "$1" """}.items():
            hook = hooks / name
            hook.write_text("#!/bin/sh\n" + script + "\n")
            hook.chmod(0o755)
        self.git(self.wt(), "config", "core.hooksPath", str(hooks))
        self.crash_git("commit")
        self.start_run(ok=False)
        head = self.git(self.wt(), "rev-parse", "HEAD")
        self.assertEqual(self.journal()["phase"], "commit")
        self.factory("resume")
        self.assertEqual(self.git(self.wt(), "rev-list", "--count", "origin/main..HEAD"), "3")
        self.assertEqual(self.git(self.wt(), "show", "HEAD:formatted.txt"), "formatted")
        self.assertIn("Change-Id: fixture", self.git(self.wt(), "log", "-1", "--format=%B"))
        self.git(self.wt(), "merge-base", "--is-ancestor", head, "HEAD")
        self.assertEqual(len(self.calls.read_text().splitlines()), 5)

    def test_interrupted_worker_keeps_lease_and_edits(self):
        builder = self.bin / "codex"
        source = builder.read_text()
        gate = self.base / "release"
        self.env["RELEASE_WORKER"] = str(gate)
        self.shim("codex", source.replace('if builder:\n    if', '''if builder and not Path("partial.txt").exists():
    import signal, time
    Path("partial.txt").write_text("work in progress")
    os.kill(int(os.environ["FIXTURE_RUNNER_PID"]), signal.SIGKILL)
    for _ in range(300):
        if Path(os.environ["RELEASE_WORKER"]).exists(): break
        time.sleep(0.1)
    sys.exit(0)
if builder:
    assert Path("partial.txt").read_text() == "work in progress"
    if'''))
        try:
            self.start_run(ok=False)
            self.assertEqual(self.journal()["phase"], "editing")
            self.assertIn("another operation is active", self.factory("resume", ok=False))
        finally:
            gate.touch()
        fd = os.open(self.directory / ".factory-runs", os.O_RDONLY)
        try:
            for _ in range(100):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            else:
                self.fail("orphaned worker did not release the lease")
        finally:
            os.close(fd)
        self.factory("resume")
        self.assertEqual(self.git(self.wt(), "show", "HEAD:partial.txt"), "work in progress")

    def test_rejected_commit_blocks_after_bounded_repairs(self):
        hooks = self.base / "hooks"
        hooks.mkdir()
        attempts = self.base / "commit-attempts"
        self.env["COMMIT_ATTEMPTS"] = str(attempts)
        hook = hooks / "commit-msg"
        hook.write_text('#!/bin/sh\necho attempt >> "$COMMIT_ATTEMPTS"\necho "missing ticket trailer" >&2\nexit 1\n')
        hook.chmod(0o755)
        self.git(self.wt(), "config", "core.hooksPath", str(hooks))
        self.assertIn("missing ticket trailer", self.start_run(ok=False))
        self.reload()
        self.assertEqual(self.data["slices"][0]["status"], "blocked")
        self.assertEqual(self.journal()["phase"], "blocked")
        self.assertIn("missing ticket trailer", self.data["slices"][0]["note"])
        self.assertEqual(self.git(self.wt(), "rev-parse", "HEAD"), self.journal()["base"])
        self.assertEqual(self.git(self.wt(), "diff", "--cached", "--name-only"), "greeting.txt")
        self.assertIn("missing ticket trailer", self.factory("resume", ok=False))
        limit = json.loads(self.cfg_path.read_text())["max_build_rounds"]
        self.assertEqual(attempts.read_text().splitlines(), ["attempt"] * limit)

    def test_builder_repairs_rejected_commit_message(self):
        hook = self.base / "hooks" / "commit-msg"
        hook.parent.mkdir()
        hook.write_text('#!/bin/sh\ngit interpret-trailers --parse "$1" | grep -qx "Ticket: EX-123" || '
                        '{ echo "ticket trailer required" >&2; exit 1; }\n')
        hook.chmod(0o755)
        self.git(self.wt(), "config", "core.hooksPath", str(hook.parent))
        builder = (self.bin / "codex").read_text()
        self.shim("codex", builder.replace('file.write_text("typo")', 'file.write_text("hello!")')
                  .replace('if os.environ.get("BAD_RESULT"):', '''if builder and "ticket trailer required" in prompt:
    import subprocess
    assert subprocess.check_output(["git", "show", ":greeting.txt"]) == b"hello!"
    result["summary"] = "Implement the greeting\\n\\nTicket: EX-123"
if os.environ.get("BAD_RESULT"):'''))
        self.start_run()
        self.assertEqual(self.journal()["round"], 2)
        self.assertEqual(self.journal()["phase"], "local")
        self.assertIn("Ticket: EX-123", self.git(self.wt(), "log", "-1", "--format=%B"))

    def test_commit_created_before_command_reports_failure(self):
        self.env["REAL_GIT"] = shutil.which("git")
        self.shim("git", '#!/bin/sh\ncase " $* " in\n'
                  '  *" commit "*) "$REAL_GIT" "$@" || exit $?; exit 1 ;;\n'
                  '  *) exec "$REAL_GIT" "$@" ;;\nesac\n')
        self.start_run()
        self.reload()
        self.assertEqual(self.data["slices"][0]["status"], "review")
        self.assertEqual(self.git(self.wt(), "rev-list", "--count", "origin/main..HEAD"), "3")
        self.assertEqual(self.journal()["head"], self.git(self.wt(), "rev-parse", "HEAD"))

    def test_repaired_message_does_not_carry_into_review_repair(self):
        hook = self.base / "hooks" / "commit-msg"
        hook.parent.mkdir()
        hook.write_text('#!/bin/sh\nif git rev-parse HEAD:greeting.txt >/dev/null 2>&1; then exit 0; fi\n'
                        'grep -q "Ticket: EX-123" "$1" || { echo "ticket trailer required" >&2; exit 1; }\n')
        hook.chmod(0o755)
        self.git(self.wt(), "config", "core.hooksPath", str(hook.parent))
        builder = (self.bin / "codex").read_text()
        self.shim("codex", builder.replace('file.write_text("typo")', 'file.write_text("hello")')
                  .replace('if os.environ.get("BAD_RESULT"):', '''if builder and "ticket trailer required" in prompt:
    result["summary"] = "Repair the first commit\\n\\nTicket: EX-123"
if os.environ.get("BAD_RESULT"):'''))
        self.start_run()
        self.assertEqual(self.journal()["round"], 3)
        self.assertEqual(self.git(self.wt(), "log", "-1", "--format=%s"), "example: implement first (round 3)")
        self.assertIn("Ticket: EX-123", self.git(self.wt(), "show", "-s", "--format=%B", "HEAD~1"))

    def test_signing_timeout_and_refusals_retry_in_the_same_round(self):
        signer = shutil.which("ssh-keygen")
        if not signer or "gpg.ssh.allowedSignersFile" not in self.git(self.wt(), "help", "--config"):
            self.skipTest("Git SSH signing unavailable")
        key = self.base / "signing-key"
        self.call(signer, "-q", "-t", "ed25519", "-N", "", "-f", key)
        allowed = self.base / "signers"
        allowed.write_text("fixture " + key.with_suffix(".pub").read_text())
        gate = self.base / "wait-for-signer"
        gate.write_text("timeout")
        self.env.update(TEST_SIGNER=signer, SIGNER_GATE=str(gate))
        self.shim("test-signer", '#!/bin/sh\nif test -f "$SIGNER_GATE"; then\n'
                  '  if grep -q timeout "$SIGNER_GATE"; then exec sleep 60; fi\n'
                  '  echo "1Password: agent returned an error" >&2; exit 1\n'
                  'fi\nexec "$TEST_SIGNER" "$@"\n')
        for name, value in {"commit.gpgSign": "true", "gpg.format": "ssh", "user.signingKey": str(key),
                            "gpg.ssh.program": "test-signer", "gpg.ssh.allowedSignersFile": str(allowed)}.items():
            self.git(self.wt(), "config", name, value)
        cfg = json.loads(self.cfg_path.read_text())
        cfg["timeout_seconds"] = 4
        self.cfg_path.write_text(json.dumps(cfg))
        self.assertIn("git timed out", self.start_run(ok=False))
        self.assertEqual(self.journal()["phase"], "commit")
        calls = self.calls.read_bytes()
        gate.write_text("refused")
        hook = self.base / "hooks" / "pre-commit"
        hook.parent.mkdir()
        hook.write_text('#!/bin/sh\necho formatted > formatted.txt\ngit add formatted.txt\n')
        hook.chmod(0o755)
        self.git(self.wt(), "config", "core.hooksPath", str(hook.parent))
        for _ in range(2):
            output = self.factory("resume", ok=False)
            self.assertIn("1Password: agent returned an error", output)
            self.assertIn("Round 1 is preserved", output)
            self.reload()
            self.assertEqual(self.data["slices"][0]["status"], "implementing")
            checkpoint = self.journal()
            self.assertEqual((checkpoint["phase"], checkpoint["round"]), ("commit", 1))
            self.assertEqual(checkpoint["tree"], self.git(self.wt(), "write-tree"))
            self.assertEqual(self.calls.read_bytes(), calls)
        gate.unlink()
        self.factory("resume")
        self.git(self.wt(), "verify-commit", "HEAD")
        self.assertEqual(self.git(self.wt(), "show", "HEAD:formatted.txt"), "formatted")

    def test_draft_survives_lost_create_response(self):
        self.pr.write_text(json.dumps(dict(state="CLOSED", headRefName="codex/example-first", isCrossRepository=False)))
        self.env["KILL_AFTER_CREATE"] = "1"
        self.start_run("--draft-pr", ok=False)
        self.reload()
        self.assertIsNone(self.data["slices"][0]["pr"])
        calls = self.calls.read_bytes()
        report = json.loads(self.factory("status", "--remote", "--json"))
        self.assertEqual(report["slices"][0]["remote_pr"]["number"], 17)
        self.assertEqual(self.journal()["phase"], "publish")
        self.factory("resume")
        self.factory("resume")
        self.reload()
        s = self.data["slices"][0]
        self.assertEqual((s["status"], s["pr"]), ("review", 17))
        self.assertEqual(s["evidence"]["a1"]["commit"], json.loads(self.pr.read_text())["headRefOid"])
        requests = [json.loads(line)[:2] for line in self.pr.with_suffix(".calls").read_text().splitlines()]
        self.assertEqual(requests.count(["pr", "create"]), 1)
        self.assertEqual(self.calls.read_bytes(), calls)

    def test_promote_existing_legacy_draft_after_ci_and_lost_response(self):
        self.start_run("--draft-pr")
        calls = self.calls.read_bytes()
        journal, = self.directory.glob(".factory-runs/first/run-*/journal.json")
        old = self.journal()
        old.pop("pr_mode")
        old.pop("approval")
        journal.write_text(json.dumps(dict(old, draft=True)))
        self.factory("resume")
        self.assertTrue(json.loads(self.pr.read_text())["isDraft"])
        self.env["CI_RESULT"] = "FAILURE"
        self.assertIn("CI / required reported FAILURE", self.factory("resume", "--ready-pr", ok=False))
        self.assertEqual(self.journal()["phase"], "ci")
        self.assertTrue(json.loads(self.pr.read_text())["isDraft"])
        self.env.update(CI_RESULT="SUCCESS", KILL_AFTER_READY="1")
        self.factory("resume", ok=False)
        self.assertFalse(json.loads(self.pr.read_text())["isDraft"])
        self.assertIn("Ready for your review", self.factory("resume"))
        self.factory("resume")
        self.reload()
        row = self.data["slices"][0]
        self.assertEqual((row["status"], row["pr"], self.journal()["phase"]), ("review", 17, "ready"))
        self.assertNotIn("Draft PR:", row["note"])
        self.assertEqual(self.calls.read_bytes(), calls)
        commands = [json.loads(line)[:2] for line in self.pr.with_suffix(".calls").read_text().splitlines()]
        self.assertEqual(commands.count(["pr", "create"]), 1)
        self.assertEqual(commands.count(["pr", "ready"]), 1)

    def test_ready_comment_recovers_after_post_and_preserves_reviewer_verdict(self):
        rationale = ("Use @types/node in prose and `npm i @types/node` in code."
                     "\n\nA longer span ``echo `@name`` keeps the literal tick."
                     "\nAn escaped opener \\`@person and an unmatched opener `@other."
                     "\n\n```sh\nnpm i @types/node\n```\n"
                     "\n   ~~~~sh\nprintf '<!-- @scope/package'\n   ~~~~\n"
                     "\n<!-- example\n\nNon-blocking finding for @another.")
        safe_rationale = (rationale.replace("@types/node in prose", "@\u200btypes/node in prose")
                          .replace("@person", "@\u200bperson").replace("@other", "@\u200bother")
                          .replace("<!-- example", "<\u200b!-- example").replace("@another", "@\u200banother"))
        self.shim("claude", (self.bin / "claude").read_text().replace('"Greeting verified."', repr(rationale)))
        self.start_run("--draft-pr")
        comments = self.pr.with_suffix(".comments")
        self.assertFalse(comments.exists())
        calls = self.calls.read_bytes()
        self.reload()
        head = self.journal()["head"]
        marker = f"<!-- factory-review:{head} -->"
        comments.write_text(json.dumps([dict(body=marker, author=dict(login="other-account"), url="someone-else")]))
        self.env["KILL_AFTER_COMMENT"] = "1"
        self.factory("resume", "--ready-pr", ok=False)
        self.assertEqual(self.journal()["phase"], "ready")
        self.assertEqual(self.journal()["review_comment_authors"], ["first-account"])
        self.reload()
        self.assertIn("Ready for your review", self.data["slices"][0]["note"])
        posted = json.loads(comments.read_text())
        self.assertEqual(len(posted), 2)
        body = posted[1]["body"]
        self.assertIn("Automated factory review", body)
        self.assertIn("claude", body)
        self.assertIn("claude-opus-5-5", body)
        self.assertIn(safe_rationale, body)
        self.assertIn(head, body)
        self.assertTrue(body.endswith(marker))
        self.env["GH_VIEWER"] = "second-account"
        self.assertIn(posted[1]["url"], self.factory("resume"))
        self.factory("resume")
        self.assertEqual(json.loads(comments.read_text()), posted)
        self.assertEqual(self.calls.read_bytes(), calls)

    def test_backfill_older_ready_handoff_from_recorded_approval(self):
        self.start_run("--ready-pr")
        journal, = self.directory.glob(".factory-runs/first/run-*/journal.json")
        state = self.journal()
        state.pop("approval")
        state.pop("review_comment_url")
        journal.write_text(json.dumps(state))
        comments = self.pr.with_suffix(".comments")
        comments.unlink()
        calls = self.calls.read_bytes()
        self.env["CI_RESULT"] = "FAILURE"
        self.factory("resume")
        self.assertEqual(self.journal()["phase"], "ready")
        posted, = json.loads(comments.read_text())
        self.assertIn("Greeting verified.", posted["body"])
        self.assertNotIn("Ready for your review:", posted["body"])
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(self.journal()["review_comment_url"], posted["url"])

    def test_changed_head_during_comment_lookup_reports_mismatch(self):
        self.env["DRIFT"] = "comment"
        result = self.start_run("--ready-pr", ok=False)
        self.assertIn("PR has not been confirmed at the reviewed commit", result)
        self.assertNotIn("Resume to retry", result)
        self.assertFalse(self.pr.with_suffix(".comments").exists())
        self.assertEqual(self.journal()["phase"], "ready")

    def test_comment_failure_keeps_ready_handoff_and_retry_truncates_rationale(self):
        rationale = "Greeting verified. " + "😀" * 35_000
        self.shim("claude", (self.bin / "claude").read_text().replace('"Greeting verified."', repr(rationale)))
        self.env["COMMENT_FORBIDDEN"] = "1"
        output = self.start_run("--ready-pr", ok=False)
        self.assertIn("PR is ready. Reviewer comment pending.", output)
        self.assertIn("HTTP 403", output)
        self.assertFalse(self.pr.with_suffix(".comments").exists())
        self.assertEqual(self.journal()["phase"], "ready")
        self.reload()
        self.assertIn("Ready for your review", self.data["slices"][0]["note"])
        self.assertIn(rationale, self.data["slices"][0]["note"])
        del self.env["COMMENT_FORBIDDEN"]
        self.factory("resume")
        posted, = json.loads(self.pr.with_suffix(".comments").read_text())
        self.assertLessEqual(len(posted["body"].encode()), 65_536)
        self.assertIn("factory delivery record for the full review", posted["body"])
        self.assertTrue(posted["body"].endswith(f"<!-- factory-review:{self.journal()['head']} -->"))

    def test_ready_run_waits_for_missing_gate_and_refuses_changed_head(self):
        self.env.update(CI_RESULT="missing", EXPECT_TITLE="fix(cli): correct the greeting")
        self.data["slices"][0]["pr_title"] = self.env["EXPECT_TITLE"]
        self.save()
        self.start_run("--draft-pr")
        cfg = json.loads(self.cfg_path.read_text())
        cfg["timeout_seconds"] = 1
        self.cfg_path.write_text(json.dumps(cfg))
        self.assertIn("still waiting for CI / required", self.factory("resume", "--ready-pr", ok=False))
        self.env.update(CI_RESULT="SUCCESS", DRIFT="second")
        self.assertIn("reviewed commit", self.factory("resume", ok=False))
        self.assertTrue(json.loads(self.pr.read_text())["isDraft"])
        self.assertFalse(self.pr.with_suffix(".comments").exists())
        self.factory("resume", "--local-only")
        self.assertEqual(self.journal()["phase"], "local")
        self.factory("resume")
        self.assertTrue(json.loads(self.pr.read_text())["isDraft"])

    def test_ready_run_creates_and_promotes(self):
        self.env.update(DUPLICATE_CHECK="1", DELAY_READY_READ="1")
        cfg = json.loads(self.cfg_path.read_text())
        cfg["ready_checks"]["a"].append("external")
        self.cfg_path.write_text(json.dumps(cfg))
        preview = self.factory("plan", "--ready-pr")
        self.assertIn("wait for CI / required, external", preview)
        self.assertIn("Ready for your review", self.factory("run", "--ready-pr"))
        pr = json.loads(self.pr.read_text())
        self.assertFalse(pr["isDraft"])
        self.assertEqual(pr["headRefOid"], self.journal()["head"])

    def test_ready_mode_fast_forwards_existing_ready_pr(self):
        self.start_run()
        branch = self.git(self.wt(), "branch", "--show-current")
        base = self.journal()["base"]
        self.git(self.wt(), "push", "origin", f"{base}:refs/heads/{branch}")
        self.pr.write_text(json.dumps(dict(number=17, state="OPEN", isDraft=False, isCrossRepository=False,
                                           url="https://github.example/owner/a/pull/17", headRefName=branch,
                                           headRefOid=base, baseRefName="main")))
        self.assertIn("Ready for your review", self.factory("resume", "--ready-pr"))
        self.assertEqual(self.git(self.wt(), "ls-remote", "origin", f"refs/heads/{branch}").split()[0],
                         self.journal()["head"])
        calls = self.pr.with_suffix(".calls").read_text()
        self.assertNotIn('"create"', calls)
        self.assertNotIn('"ready"', calls)
        report = json.loads(self.factory("status", "--json"))
        self.assertEqual(report["slices"][0]["factory"]["pr_mode"], "ready")
        self.assertFalse(report["slices"][0]["factory"]["draft"])

    def test_draft_resume_reconciles_promotion_without_repeating_it(self):
        self.env["KILL_AFTER_READY"] = "1"
        self.start_run("--ready-pr", ok=False)
        self.assertEqual(self.journal()["phase"], "ci")
        self.assertIn("PR already marked ready", self.factory("resume", "--draft-pr"))
        self.assertEqual(self.journal()["phase"], "drafted")
        self.assertFalse(json.loads(self.pr.read_text())["isDraft"])
        self.assertIn("Ready for your review", self.factory("resume", "--ready-pr"))

    def test_spec_preflights_gates_and_continues_after_independent_ci_failure(self):
        self.data["slices"].append(self.slice("second", "b", []))
        self.data["slices"][1]["factory_checks"] = self.data["slices"][0]["factory_checks"]
        self.save()
        cfg = json.loads(self.cfg_path.read_text())
        cfg["repo_checks"]["b"] = []
        self.cfg_path.write_text(json.dumps(cfg))
        self.assertIn("configure the CI checks for b", self.factory("run", "--ready-pr", ok=False))
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.pr.exists())
        cfg["ready_checks"]["b"] = ["CI / required"]
        self.cfg_path.write_text(json.dumps(cfg))
        self.env["CI_RESULT"] = "FAILURE"
        self.assertIn("CI / required reported FAILURE", self.factory("run", "--ready-pr", ok=False))
        self.assertTrue(json.loads(self.pr.read_text())["isDraft"])
        self.assertFalse(json.loads(self.pr.with_name("pr-b.json").read_text())["isDraft"])
        self.reload()
        self.assertEqual([s["status"] for s in self.data["slices"]], ["review", "review"])

    def test_interrupt_after_push_then_change_handoff(self):
        self.crash_git("push")
        self.start_run("--draft-pr", ok=False)
        self.assertFalse(self.pr.exists())
        self.assertEqual(self.journal()["phase"], "publish")
        self.factory("resume", "--local-only")
        self.assertEqual(self.journal()["phase"], "local")
        self.assertFalse(self.pr.exists())
        self.factory("resume", "--draft-pr")
        self.assertEqual(self.journal()["phase"], "drafted")

    def test_opt_in_after_local_handoff_and_reuse(self):
        self.start_run()
        self.factory("resume", "--local-only")
        self.assertFalse(self.pr.with_suffix(".calls").exists())
        self.reload()
        s = self.data["slices"][0]
        head = self.git(self.wt(), "rev-parse", "HEAD")
        self.git(self.wt(), "push", "origin", s["branch"])
        self.pr.write_text(json.dumps(dict(number=17, state="OPEN", isDraft=True, isCrossRepository=False,
                                           url="https://github.example/owner/a/pull/17", headRefName=s["branch"],
                                           headRefOid=head, baseRefName="main")))
        matching = self.pr.read_text()
        for conflict in ({"baseRefName": "release"}, {"isDraft": False}):
            self.pr.write_text(json.dumps(dict(json.loads(matching), **conflict)))
            self.assertIn("existing PR does not match", self.factory("resume", "--draft-pr", ok=False))
            self.reload()
            self.assertIsNone(self.data["slices"][0]["pr"])
        self.pr.write_text(json.dumps(dict(json.loads(matching), state="MERGED")))
        self.assertIn("already merged", self.factory("resume", "--draft-pr", ok=False))
        self.pr.write_text(matching)
        self.factory("resume", "--draft-pr")
        self.assertNotIn('"create"', self.pr.with_suffix(".calls").read_text())
        self.reload()
        self.assertEqual(self.data["slices"][0]["pr"], 17)
        self.pr.unlink()
        self.assertIn("Cannot read recorded PR #17", self.factory("resume", "--draft-pr", ok=False))
        self.assertNotIn('"create"', self.pr.with_suffix(".calls").read_text())

    def test_legacy_review_requires_explicit_publish_and_current_evidence(self):
        self.start()
        self.change()
        self.verified()
        self.data["slices"][0]["status"] = "review"
        self.save()
        self.factory("resume")
        self.assertFalse(self.pr.with_suffix(".calls").exists())
        self.data["working_agreement"] = "Push the reviewed slice and open its draft."
        self.save()
        self.assertIn("working agreement changed", self.factory("resume", ok=False))
        self.factory("resume", "--draft-pr")
        self.assertFalse(self.calls.exists())
        self.reload()
        self.assertEqual(self.data["slices"][0]["pr"], 17)

    def test_refuse_unrelated_remote_and_stale_review(self):
        self.start_run()
        self.reload()
        branch = self.data["slices"][0]["branch"]
        seed = self.seeds["a"]
        (seed / "other").write_text("different")
        self.git(seed, "add", "other")
        self.git(seed, "commit", "-m", "someone else's work")
        self.git(seed, "push", "origin", "HEAD:" + branch)
        self.assertIn("refusing to overwrite", self.factory("resume", "--draft-pr", ok=False))
        self.assertEqual(self.git(seed, "ls-remote", "origin", "refs/heads/" + branch).split()[0],
                         self.git(seed, "rev-parse", "HEAD"))
        self.change()
        self.assertIn("commit changed", self.factory("resume", ok=False))
        self.assertFalse(self.pr.exists())

    def test_legacy_partial_edits_require_ownership(self):
        self.start()
        (self.directory / ".factory-runs/first/run-old/round-1").mkdir(parents=True)
        (self.wt() / "partial.txt").write_text("legacy edit")
        self.assertIn("--adopt-edits", self.factory("resume", ok=False))
        self.factory("resume", "--adopt-edits")
        self.assertEqual(self.git(self.wt(), "show", "HEAD:partial.txt"), "legacy edit")


class CompletionDescriptionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "factory"))
        import completion
        self.module = completion

    def test_description_replaces_owned_section_preserving_prose_and_size(self):
        c = self.module
        s = {"id": "first", "criteria": ["a1"], "evidence": {"a1": {"check": "passed"}}}
        criteria = {"a1": "behavior"}
        a = c.reviewed_description(s, criteria, "a" * 40, "Old rationale")
        pr = {"body": "Maintainer intro\n\n" + a + "\n\nMaintainer footer", "url": "https://example/pr/1"}
        b = c.final_body(pr, "spec", s, criteria, "b" * 40,
                         "Reviewed commit: quoted\n" + "é" * 70000, "https://example/review/B", a)
        self.assertLessEqual(len(b.encode()), 65536)
        self.assertIn("Maintainer intro", b)
        self.assertIn("Maintainer footer", b)
        self.assertNotIn("Old rationale", b)
        self.assertEqual(len(c.REVIEW_LINE.findall(b)), 1)
        pr["body"] = b
        self.assertEqual(b, c.final_body(pr, "spec", s, criteria, "b" * 40,
                                        "Reviewed commit: quoted\n" + "é" * 70000, "https://example/review/B", a))

    def test_current_section_is_final_and_quoted_markers_are_literal(self):
        c = self.module
        s = {"id": "first", "criteria": ["a1"], "evidence": {"a1": {"check": "passed"}}}
        rationale = "Use `" + c.SECTION_END + "`\n```\n" + c.SECTION_START + "\n```"
        body = c.reviewed_description(s, {"a1": "behavior"}, "a"*40, rationale)
        pr = {"body": "\n  " + body + "\n  ", "url": "https://example/pr/1"}
        for _ in range(5):
            self.assertEqual(body, c.final_body(pr, "spec", s, {"a1": "behavior"},
                                              "a"*40, rationale, "https://example/review", None))
        self.assertEqual(body.count(c.SECTION_START), 1)
        self.assertEqual(body.count(c.SECTION_END), 1)
        pr["body"] = body.replace(c.SECTION_END, "") + "\nmaintainer note"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            c.final_body(pr, "spec", s, {"a1": "behavior"}, "a"*40, rationale, "url", None)

    def test_clock_skew_does_not_reject_new_github_run(self):
        from unittest.mock import patch
        c = self.module
        row = dict(id=2, created_at="2026-01-01T00:00:01Z", status="completed", conclusion="success")
        edit = dict(previous={"CI": 1}, started="2099-01-01T00:00:00Z")
        with patch.object(c, "run", return_value='{"jobs":[{"name":"required","conclusion":"success"}]}'):
            self.assertEqual(c.check_workflows("repo", {"lastEditedAt": "2026-01-01T00:00:00Z"},
                                             ["CI / required"], {"CI": row}, edit), [])

    def test_merge_poll_recovers_from_stale_state_and_concurrent_merge(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        c = self.module
        pr = dict(state="OPEN", isDraft=False, isCrossRepository=False, number=1,
                  headRefName="slice", headRefOid="a"*40, baseRefName="main",
                  reviewDecision=None, isInMergeQueue=False, url="https://example/pr/1",
                  mergeStateStatus="UNSTABLE", isMergeQueueEnabled=False, body="current")
        d = SimpleNamespace(spec="spec", target=lambda repo: "main", repos={"repo": {"url": "target", "default": "main"}})
        st = dict(head="a"*40, ready_checks=[], ci_timeout=10, expected={"criteria": {}}, review_comment_url="url")
        j = SimpleNamespace(state=st)
        s = {"repo": "repo", "branch": "slice", "pr": 1}
        # The last optional check completed after the first PR state lookup.
        with patch.object(c, "graphql", side_effect=[{"node": pr}, {"node": dict(pr, mergeStateStatus="CLEAN")},
                                                    {"node": dict(pr, state="MERGED")}]), \
                patch.object(c, "lookup", return_value=dict(pr, statusCheckRollup=[])), \
                patch.object(c, "final_body", return_value="current"), patch.object(c, "wait_for"):
            c.merge_reviewed(d, j, s, {"url": pr["url"], "id": "id"}, "", lambda: None)
        # Another actor merged the PR while its check rollup was being fetched.
        with patch.object(c, "graphql", side_effect=[{"node": pr}, {"node": dict(pr, state="MERGED")}]), \
                patch.object(c, "lookup", return_value=dict(pr, state="MERGED", statusCheckRollup=[])), \
                patch.object(c, "final_body", return_value="current"), patch.object(c, "wait_for"):
            c.merge_reviewed(d, j, s, {"url": pr["url"], "id": "id"}, "", lambda: None)

    def test_inconsistent_pr_responses_observe_polling_deadline(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        c = self.module
        pr = dict(state="OPEN", isDraft=False, isCrossRepository=False, number=1,
                  headRefName="slice", headRefOid="a"*40, baseRefName="main",
                  reviewDecision=None, isInMergeQueue=False, url="https://example/pr/1",
                  mergeStateStatus="UNSTABLE", isMergeQueueEnabled=False, body="current")
        d = SimpleNamespace(spec="spec", target=lambda repo: "main", repos={"repo": {"url": "target", "default": "main"}})
        st = dict(head="a"*40, ready_checks=[], ci_timeout=1, expected={"criteria": {}}, review_comment_url="url")
        j = SimpleNamespace(state=st)
        s = {"repo": "repo", "branch": "slice", "pr": 1}
        for changed in (dict(pr, state="MERGED"), dict(pr, headRefOid="b"*40)):
            with self.subTest(change=changed), \
                    patch.object(c, "graphql", return_value={"node": pr}), \
                    patch.object(c, "lookup", return_value=dict(changed, statusCheckRollup=[])), \
                    patch.object(c, "final_body", return_value="current"), \
                    patch.object(c.time, "monotonic", side_effect=[0, 2]), \
                    patch.object(c.time, "sleep") as sleep:
                with self.assertRaisesRegex(ValueError, "still waiting for consistent PR head"):
                    c.merge_reviewed(d, j, s, {"url": pr["url"], "id": "id"}, "", lambda: None)
                sleep.assert_not_called()
        with patch.object(c, "graphql", side_effect=[{"node": pr}, {"node": dict(pr, mergeStateStatus="CLEAN")}]), \
                patch.object(c, "lookup", return_value=dict(pr, statusCheckRollup=[])), \
                patch.object(c, "final_body", return_value="current"), \
                patch.object(c.time, "monotonic", side_effect=[0, 2]):
            with self.assertRaisesRegex(ValueError, "still waiting for consistent GitHub mergeability"):
                c.merge_reviewed(d, j, s, {"url": pr["url"], "id": "id"}, "", lambda: None)

    def test_queue_field_lag_is_confirmed_before_reporting_removal(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        c = self.module
        pr = dict(state="OPEN", isDraft=False, isCrossRepository=False, number=1,
                  headRefName="slice", headRefOid="a"*40, baseRefName="main",
                  reviewDecision=None, isInMergeQueue=True, url="https://example/pr/1")
        states = [pr, dict(pr, isInMergeQueue=False), dict(pr, state="MERGED")]
        d = SimpleNamespace(target=lambda repo: "main", repos={"repo": {"url": "target", "default": "main"}})
        j = SimpleNamespace(state={"head": "a"*40, "ready_checks": ["CI / required"], "ci_timeout": 10})
        with patch.object(c, "graphql", side_effect=[{"node": p} for p in states]), patch.object(c, "wait_for") as wait:
            c.merge_reviewed(d, j, {"repo": "repo", "branch": "slice", "pr": 1}, {"url": pr["url"], "id": "id"}, "", lambda: None)
            self.assertEqual(wait.call_count, 2)


class WorkerLeaseTests(unittest.TestCase):
    def test_background_descendant_cannot_keep_lease(self):
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "factory"))
        from agents import process
        from delivery import exclusive
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            marker = directory / "keep-running"
            marker.touch()
            # Fork and detach without closing descriptors, as a native tool can.
            script = """import os, time
from pathlib import Path
if os.fork() == 0:
    os.setsid()
    for i in range(200):
        if not Path('keep-running').exists(): break
        time.sleep(.05)
    os._exit(0)
"""
            try:
                with exclusive(directory):
                    self.assertEqual(process([sys.executable, "-c", script], directory, "", directory / "log", 5), 0)
                with exclusive(directory):
                    pass
            finally:
                marker.unlink()


if __name__ == "__main__":
    unittest.main()
