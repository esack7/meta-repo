"""Reconcile a whole spec against fetched Git history and exact package inputs."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile

from agents import AgentUnavailable, FactoryError, process, tail
from delivery import AwaitingMerge, SHARED, atomic_json, eligible_predecessor, exclusive, git
from journal import run_root
from package_evidence import gates, inputs, passed


def fetch_base(d, repo):
    d.reset_observations(repo)
    ref, _ = d.paths(repo)
    base = d.target(repo)
    try:
        if base != d.repos[repo]["default"]:
            default = d.repos[repo]["default"]
            git(ref, "fetch", "--no-tags", "origin", f"+refs/heads/{default}:refs/remotes/origin/{default}")
            if not git(ref, "ls-remote", "--heads", "origin", "refs/heads/" + base):
                receipt = d.load()["integration"]["repositories"].get(repo, {})
                if not receipt.get("pr"):
                    raise FactoryError(f"{repo}: active spec branch disappeared; refusing to recreate it")
                d.confirm_integration(repo)
                return
        git(ref, "fetch", "--no-tags", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        if base != d.repos[repo]["default"]:
            from integration import check_tip
            check_tip(d, repo, git(ref, "rev-parse", "refs/remotes/origin/" + base))
    except ValueError as exc:
        raise FactoryError(f"could not fetch the configured target branch: {exc}") from exc


def package_sources(d, consumer, delivery, refresh=False):
    slices = {s["id"]: s for s in delivery["slices"]}
    producers = {producer for producer, _, _ in gates(consumer, slices)}
    if refresh:
        for repo in sorted({slices[p]["repo"] for p in producers}):
            fetch_base(d, repo)
    for producer in sorted(producers):
        source = slices[producer]
        proof = d.confirm_merge(source, require_pr=True)
        slices[producer] = dict(source, merge_evidence=proof)
    return slices


def package_reports(d, consumer, slices, commit, directory, timeout, cached=()):
    """Reuse a passing report only for the same mode, scripts and both commits."""
    reports = []
    for expected in inputs(consumer, slices, commit):
        match = next((r for r in cached if passed(r, expected)), None)
        if match:
            reports.append(match)
            continue
        attempt = Path(tempfile.mkdtemp(prefix="package-", dir=directory))
        output = attempt / "result.json"
        log = attempt / "check.log"
        command = [sys.executable, SHARED.parent / "verify-packages/scripts/verify-packages.py",
                   d.project_map, d.spec, expected["producer"], expected["consumer"],
                   "--producer-commit", expected["producer_commit"], "--consumer-commit", commit,
                   "--mode", expected["mode"], "--report", output]
        for check in expected["checks"]:
            command.extend(["--check", check])
        try:
            rc = process(command, d.root, "", log, timeout)
        except AgentUnavailable as exc:
            raise FactoryError(f"{expected['mode']} package check timed out after {timeout}s for "
                               f"{expected['producer']} → {expected['consumer']}: {exc}\n{tail(log, 1500)}") from exc
        if rc:
            raise FactoryError(f"{expected['mode']} package check failed for {expected['producer']} → "
                               f"{expected['consumer']} (see {log}): {tail(log, 1500)}")
        report = json.loads(output.read_text())
        if not passed(report, expected):
            raise FactoryError(f"package report does not match the requested inputs: {output}")
        reports.append(report)
    return reports


def reconcile(d):
    d.reset_observations()
    original = d.load()
    data = deepcopy(original)
    slices = {s["id"]: s for s in data["slices"]}
    # Map eligible predecessors to freshly confirmed branch heads. A manual
    # merge can unlock work before it has acceptance evidence of its own.
    ready = {}
    checked, waiting, issues = [], {}, {}
    fetched = {}
    for sid, s in slices.items():
        prior_status = s["status"]
        missing = [dep for dep in s["depends_on"] if dep not in ready]
        dependency_wait = "awaiting dependencies: " + ", ".join(missing)
        if s["status"] not in {"review", "merged", "verified"}:
            if s["status"] == "blocked":
                issues[sid] = s["note"]
            elif s["status"] == "implementing":
                waiting[sid] = "implementation in progress; use factory resume for an interrupted run"
            elif missing:
                waiting[sid] = dependency_wait
            continue
        repo = s["repo"]
        try:
            if repo not in fetched:
                try:
                    fetch_base(d, repo)
                    fetched[repo] = None
                except (OSError, ValueError) as exc:
                    fetched[repo] = str(exc)
            if fetched[repo]:
                raise FactoryError(fetched[repo])
            proof = d.merged(s, require_pr=True)
            if missing:
                waiting[sid] = dependency_wait
                continue
            if prior_status == "merged" and eligible_predecessor(s):
                ready[sid] = proof["head"]
                if set(s.get("evidence", {})) != set(s["criteria"]):
                    waiting[sid] = "merge confirmed; record outstanding acceptance evidence"
                    continue
            outstanding = [dep for dep in s["depends_on"] if dep not in checked]
            if outstanding and prior_status != "verified":
                waiting[sid] = "awaiting acceptance evidence for dependencies: " + ", ".join(outstanding)
                continue
            d.check_acceptance(s, data["criteria"], proof["head"])
            if s.get("package_checks"):
                timeout = json.loads((d.root / "factory/config.json").read_text())["timeout_seconds"]
                if type(timeout) is not int or timeout <= 0:
                    raise FactoryError("timeout_seconds must be a positive integer")
                reports = package_reports(d, s, slices, proof["commit"], run_root(d), timeout,
                                          s.get("package_evidence", []))
                s["package_evidence"] = reports
            else:
                s.pop("package_evidence", None)
            s.update(status="verified", merge_evidence=proof)
            ready[sid] = proof["head"]
            checked.append(sid)
        except AwaitingMerge as exc:
            if prior_status in {"merged", "verified"}:
                issues[sid] = f"recorded merge no longer confirmed: {exc}"
            else:
                waiting[sid] = str(exc)
        except (OSError, ValueError) as exc:
            issues[sid] = str(exc)

    with exclusive(d.directory):
        if (d.directory / ".delivery.lock").exists() or d.load() != original:
            raise FactoryError("delivery record changed or is locked; retry verification")
        for sid, head in ready.items():
            s = slices[sid]
            ref, _ = d.paths(s["repo"])
            if git(ref, "rev-parse", "refs/heads/" + s["branch"]) != head:
                raise FactoryError(f"{sid}: head changed during verification; retry")
        d.validate(data)
        slices_verified = bool(slices) and len(checked) == len(slices) and not d.completion_errors(data, include_integration=False)
        for repo, receipt in data.get("integration", {}).get("repositories", {}).items():
            try:
                proof = d.confirm_integration(repo, data)
                receipt.update(merge_evidence=proof, current_head=proof["head"],
                               human_resolutions=proof.get("human_resolutions", []))
            except AwaitingMerge:
                pass
            except ValueError as exc:
                issues["integration-" + repo] = str(exc)
        gaps = d.completion_errors(data)
        if data != original:
            atomic_json(d.path, data)
    return {"spec": d.spec, "verified": bool(slices) and len(checked) == len(slices) and not gaps and not issues,
            "integration": data.get("integration"),
            "slices_verified": slices_verified and not issues,
            "verified_slices": checked, "eligible_predecessors": list(ready), "total_slices": len(slices), "waiting": waiting,
            "issues": issues, "acceptance_gaps": gaps,
            "evidence": {sid: {"merge": slices[sid]["merge_evidence"], "criteria": slices[sid]["evidence"],
                               "packages": slices[sid].get("package_evidence", [])} for sid in checked},
            "criteria": {c: [sid for sid in checked if c in slices[sid]["criteria"]] for c in data["criteria"]}}


def show_verification(report):
    count = len(report["verified_slices"])
    state = "VERIFIED" if report["verified"] else "incomplete"
    print(f"Spec {report['spec']}: {state} ({count}/{report['total_slices']} slices verified)")
    for category in ("waiting", "issues"):
        for sid, reason in report[category].items():
            print(f"{sid}: {reason}")
    for gap in report["acceptance_gaps"]:
        print("Acceptance:", gap)
    if report["verified"]:
        for criterion, covered in report["criteria"].items():
            print(f"{criterion}: verified by {', '.join(covered)}")
    for repo, receipt in (report.get("integration") or {}).get("repositories", {}).items():
        resolutions = receipt.get("merge_evidence", {}).get("human_resolutions", [])
        if resolutions:
            print(f"{repo}: Human-reviewed conflict resolutions: {', '.join(resolutions)}")
