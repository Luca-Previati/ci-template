#!/usr/bin/env python3
"""Black-box GitHub PR planning-status experiment. Python 3.9+, gh, git.

Default: print experiment plan, no network changes. --run creates uniquely
named branches and PRs in the explicitly selected repository. All merges
target generated, disposable base branches; existing PRs are never edited.
Results and raw API responses are recorded incrementally. See --help.
"""
import argparse
import csv
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

STATUS_FIELDS = "id name category { key name state stateReason }"
PR_FIELDS = f"""
  id number url title state isDraft merged mergedAt closedAt updatedAt
  baseRefName headRefName headRefOid reviewDecision
  viewerCanSetPlanningStatus
  planningStatus {{ {STATUS_FIELDS} }}
"""
PROBE = f"""
query($owner: String!, $repo: String!, $number: Int!) {{
  repository(owner: $owner, name: $repo) {{
    pullRequest(number: $number) {{ {PR_FIELDS} }}
  }}
}}
"""
CATALOG = f"""
query($owner: String!, $repo: String!, $cursor: String) {{
  repository(owner: $owner, name: $repo) {{
    planningStatuses(first: 100, after: $cursor) {{
      nodes {{ {STATUS_FIELDS} }}
      pageInfo {{ hasNextPage endCursor }}
    }}
  }}
}}
"""
SET_STATUS = f"""
mutation($pr: ID!, $status: ID!) {{
  setPullRequestStatus(input: {{pullRequestId: $pr, statusId: $status}}) {{
    pullRequest {{ {PR_FIELDS} }}
  }}
}}
"""

# Actions deliberately express native lifecycle operations, not status names.
# A normal sequence is independent of every other scenario.
CORE = {
    "regular": [
        "create_ready", "push_ready", "to_draft", "push_draft",
        "ready", "close_ready", "reopen_ready", "push_reopened_ready",
        "to_draft_from_reopened", "close_draft", "reopen_draft",
        "push_reopened_draft", "ready_from_reopened",
        "close_ready_again", "push_closed_ready", "reopen_ready_again",
        "close_reopened_ready", "reopen_ready_third",
    ],
    "draft": [
        "create_draft", "push_draft", "close_draft", "push_closed_draft",
        "reopen_draft", "push_reopened_draft", "close_reopened_draft",
        "reopen_draft_again", "ready_from_reopened", "push_ready",
    ],
    "merge-ready": ["create_ready", "merge"],
    "merge-reopened": ["create_ready", "close_ready", "reopen_ready", "merge"],
}
EXTRA = ["manual-ready", "manual-draft", "manual-merged", "reviews"]
REVIEW_STEPS = [
    "create_ready", "request_review", "remove_review_request",
    "request_review_again", "review_comment", "request_changes",
    "push_after_changes", "approve", "push_after_approval",
]


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def write_json(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


class Failure(RuntimeError):
    pass


class CommandFailure(Failure):
    """The command returned nonzero; its exact output was saved."""
    pass


def data_of(response):
    if not isinstance(response, dict) or response.get("errors"):
        raise Failure("GraphQL response contains errors; inspect raw output")
    return response.get("data") or {}


def flatten(pr, prefix):
    status = (pr or {}).get("planningStatus") or {}
    category = status.get("category") or {}
    values = {
        "state": (pr or {}).get("state"),
        "draft": (pr or {}).get("isDraft"),
        "merged": (pr or {}).get("merged"),
        "head": (pr or {}).get("headRefOid"),
        "status_id": status.get("id"), "status_name": status.get("name"),
        "category_key": category.get("key"), "category_name": category.get("name"),
        "category_state": category.get("state"), "category_reason": category.get("stateReason"),
    }
    return {prefix + k: v for k, v in values.items()}


def signature(pr):
    return json.dumps({
        k: pr.get(k) for k in ("state", "isDraft", "merged", "headRefOid", "planningStatus")
    }, sort_keys=True)


class Lab:
    def __init__(self, args, folder, run_id):
        self.a, self.folder, self.run_id = args, folder, run_id
        self.owner, self.repo = args.repo.split("/")
        self.prefix = "status-lab/" + run_id
        self.rows = []
        self.commands = 0
        self.prs = {}
        self.branches = {}
        self.catalog = []
        self.login = None
        self.reviewer = None
        self.clone = None
        self.env = os.environ.copy()
        self.env.pop("GH_REVIEWER_TOKEN", None)
        self.env.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
        # Do not let an ambient GH_REPO select another repository.
        self.env.pop("GH_REPO", None)

    def add_plan(self, case, steps):
        for step in steps:
            self.rows.append(dict(case=case, action=step, result="pending"))
        self.report()

    def report(self):
        write_json(self.folder / "coverage.json", self.rows)
        columns = ["case", "action", "result", "reason", "pr", "started", "finished",
                   "changed_across_samples", "before_file", "after_file"]
        columns += list(flatten(None, "before_")) + list(flatten(None, "after_"))
        tmp = self.folder / "transitions.csv.tmp"
        with tmp.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(self.rows)
        tmp.replace(self.folder / "transitions.csv")
        write_json(self.folder / "resources.json", {
            "repository": self.a.repo, "run_id": self.run_id, "branch_prefix": self.prefix,
            "branches": self.branches, "pull_requests": self.prs
        })

    def command(self, label, args, *, input_text=None, reviewer=False, cwd=None, check=True):
        self.commands += 1
        stem = self.folder / "raw" / f"{self.commands:05d}-{re.sub(r'[^a-zA-Z0-9_-]', '_', label)[:75]}"
        env = self.env.copy()
        if reviewer:
            env["GH_TOKEN"] = os.environ["GH_REVIEWER_TOKEN"]
        t0 = now()
        timed_out = False
        try:
            p = subprocess.run(args, input=input_text, text=True, encoding="utf-8",
                               errors="replace", capture_output=True, env=env, cwd=cwd,
                               timeout=self.a.command_timeout)
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            err = e.stderr or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            rc, timed_out = -1, True
        # The token is passed via environment only; never recorded in command arguments.
        output = stem.with_suffix(".stdout")
        output.write_text(out, encoding="utf-8")
        stem.with_suffix(".stderr").write_text(err, encoding="utf-8")
        write_json(stem.with_suffix(".meta.json"), {
            "argv": args, "started": t0, "finished": now(), "returncode": rc,
            "timed_out": timed_out, "actor": "reviewer" if reviewer else "author",
            "stdout": str(output.relative_to(self.folder))
        })
        if rc and check:
            # Do not retry writes automatically; a timeout may have committed the action.
            kind = Failure if timed_out else CommandFailure
            raise kind(f"{label}: exit {rc}; see {output.name} and matching stderr")
        return out, str(output.relative_to(self.folder)), rc

    def api(self, label, endpoint, *flags, reviewer=False, check=True):
        out, file, rc = self.command(label, ["gh", "api", endpoint, *flags],
                                     reviewer=reviewer, check=check)
        try:
            obj = json.loads(out)
        except json.JSONDecodeError:
            if check:
                raise Failure(f"{label}: invalid JSON; see {file}")
            obj = None
        return obj, file, rc

    def graphql(self, label, query, *flags, check=True):
        return self.api(label, "graphql", "-f", "query=" + query, *flags, check=check)

    def repo_flags(self):
        return ["-f", "owner=" + self.owner, "-f", "repo=" + self.repo]

    def read_pr(self, n, label):
        data, path, _ = self.graphql(label, PROBE, *self.repo_flags(), "-F", f"number={n}")
        pr = (data_of(data).get("repository") or {}).get("pullRequest")
        if not isinstance(pr, dict):
            raise Failure(f"PR #{n} unavailable; see {path}")
        return pr, path

    def read_catalog(self):
        cursor = None
        while True:
            flags = self.repo_flags()
            if cursor is not None:
                flags += ["-f", "cursor=" + cursor]
            res, _, _ = self.graphql("planning-status-catalog", CATALOG, *flags)
            connection = (data_of(res).get("repository") or {}).get("planningStatuses")
            if not isinstance(connection, dict):
                raise Failure("Planning status connection unavailable")
            self.catalog.extend(connection["nodes"])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                break
            next_cursor = page["endCursor"]
            if not next_cursor or next_cursor == cursor:
                raise Failure("Invalid catalog pagination")
            cursor = next_cursor
        if not self.catalog:
            raise Failure("No native statuses returned")
        write_json(self.folder / "planning-statuses.json", self.catalog)

    def git(self, label, *args, input_text=None):
        out, _, _ = self.command(label, [
            "git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
            "-c", "user.name=Planning status experiment",
            "-c", f"user.email={self.login}@users.noreply.github.com",
            *args], input_text=input_text, cwd=self.clone)
        return out.strip()

    def setup(self):
        for tool in ("git", "gh"):
            if not shutil.which(tool):
                raise Failure(f"Missing dependency: {tool}")
        viewer, _, _ = self.api("viewer", "user")
        self.login = viewer["login"]
        info, _, _ = self.api("repository", "repos/" + self.a.repo)
        if info["full_name"].lower() != self.a.repo.lower():
            raise Failure("Repository identity mismatch")
        if info.get("archived") or info.get("disabled"):
            raise Failure("Repository is not writable")
        self.default = info["default_branch"]
        try:
            self.read_catalog()
        except (Failure, KeyError, ValueError) as e:
            self.catalog = []
            write_json(self.folder / "catalog-error.json", {"error": str(e)})
            print("Native status catalog unavailable; manual scenarios will be skipped.", file=sys.stderr)
        if "reviews" in self.a.cases and os.environ.get("GH_REVIEWER_TOKEN"):
            v, _, _ = self.api("reviewer-viewer", "user", reviewer=True)
            if v.get("login", "").lower() == self.login.lower():
                print("Reviewer token belongs to the author; review tests will be skipped.")
            else:
                self.reviewer = v["login"]
        self.git("init", "init", "-q")
        self.git("remote", "remote", "add", "origin", "https://github.com/" + self.a.repo + ".git")
        self.git("fetch", "fetch", "--depth=1", "--no-tags", "origin", "refs/heads/" + self.default)
        self.base_sha = self.git("base-sha", "rev-parse", "FETCH_HEAD")

    def push_ref(self, case, branch, sha):
        if not branch.startswith(self.prefix + "/"):
            raise Failure("Safety guard: refusing to push outside generated branch prefix")
        # Record intent before the write, so an interrupted run still names the ref.
        self.branches.setdefault(case, {})[branch] = sha
        self.report()
        self.git("push-" + case, "push", "origin", f"{sha}:refs/heads/{branch}")

    def new_commit(self, case, parent, label):
        # Git plumbing: no checkout, no modifications to the user's working tree,
        # no running repository code. A distinct sentinel creates a real diff.
        sentinel = f"pr-status-lab-{self.run_id}-{case}.txt"
        self.git("read-tree", "read-tree", parent)
        blob = self.git("hash-object", "hash-object", "-w", "--stdin",
                        input_text=f"Planning status experiment {self.run_id}\n{label}\n{uuid.uuid4().hex}\n")
        self.git("update-index", "update-index", "--add", "--cacheinfo", f"100644,{blob},{sentinel}")
        tree = self.git("write-tree", "write-tree")
        return self.git("commit-tree", "commit-tree", tree, "-p", parent,
                        "-m", f"test: planning status probe ({label})")

    def create(self, case, draft):
        base, head = f"{self.prefix}/{case}-base", f"{self.prefix}/{case}-head"
        self.push_ref(case, base, self.base_sha)
        sha = self.new_commit(case, self.base_sha, "open PR")
        self.push_ref(case, head, sha)
        # A JSON REST creation call returns the PR number reliably, with no UI prompts.
        p, _, _ = self.api("create-pr", f"repos/{self.a.repo}/pulls", "--method", "POST",
                           "-f", f"title=[status-lab {self.run_id}] {case}",
                           "-f", "body=Disposable planning-status experiment; no production changes.",
                           "-f", "head=" + head, "-f", "base=" + base,
                           "-F", f"draft={str(draft).lower()}")
        resource = {"number": p["number"], "url": p["html_url"], "base": base,
                    "head": head, "head_sha": sha}
        self.prs[case] = resource
        self.report()
        return resource

    def guarded(self, resource, pr):
        if (pr["baseRefName"] != resource["base"] or
                pr["headRefName"] != resource["head"] or
                not pr["baseRefName"].startswith(self.prefix + "/") or
                not pr["headRefName"].startswith(self.prefix + "/")):
            raise Failure("Safety guard: PR branch changed or is not isolated")
        # A closed PR can retain the previous head OID after a branch push.
        # Verify the actual remote ref rather than trusting that stale snapshot.
        remote = self.git("verify-head", "ls-remote", "--heads", "origin",
                          "refs/heads/" + resource["head"]).split()
        if not remote or remote[0] != resource["head_sha"]:
            raise Failure("Safety guard: unexpected remote head; refusing mutation")
        if (pr.get("headRefOid") != resource["head_sha"] and
                pr.get("state") != "CLOSED"):
            raise Failure("Safety guard: unexpected PR head commit; refusing mutation")

    def gh_pr(self, action, n, *flags):
        self.command(action, ["gh", "pr", action, str(n), "--repo", self.a.repo, *flags])

    def perform(self, case, action, resource, before):
        if action.startswith("create_"):
            if resource is not None:
                raise Failure("PR already created")
            draft = action == "create_draft"
            resource = self.create(case, draft)
            return resource, lambda p: p["state"] == "OPEN" and p["isDraft"] == draft
        self.guarded(resource, before)
        n = resource["number"]
        if action.startswith("push"):
            sha = self.new_commit(case, resource["head_sha"], action)
            self.push_ref(case, resource["head"], sha)
            resource["head_sha"] = sha
            self.report()
            # Closed PRs may retain the prior displayed head until reopening.
            return resource, (lambda p: True) if before["state"] != "OPEN" else (
                lambda p: p.get("headRefOid") == sha and p["state"] == "OPEN")
        if action.startswith("close"):
            if before["state"] != "OPEN" or before["isDraft"] != ("draft" in action):
                raise Failure("Close precondition failed")
            self.gh_pr("close", n)
            return resource, lambda p: p["state"] == "CLOSED" and not p["merged"]
        if action.startswith("reopen"):
            if before["state"] != "CLOSED" or before["merged"]:
                raise Failure("Reopen precondition failed")
            draft = before["isDraft"]
            self.gh_pr("reopen", n)
            return resource, lambda p: p["state"] == "OPEN" and p["isDraft"] == draft
        if action.startswith("to_draft"):
            if before["state"] != "OPEN" or before["isDraft"]:
                raise Failure("Convert-to-draft precondition failed")
            self.gh_pr("ready", n, "--undo")
            return resource, lambda p: p["state"] == "OPEN" and p["isDraft"]
        if action.startswith("ready"):
            if before["state"] != "OPEN" or not before["isDraft"]:
                raise Failure("Ready-for-review precondition failed")
            self.gh_pr("ready", n)
            return resource, lambda p: p["state"] == "OPEN" and not p["isDraft"]
        if action == "merge":
            if before["state"] != "OPEN" or before["isDraft"]:
                raise Failure("Merge precondition failed")
            # No --admin, auto-merge, queue, or branch deletion. Match tested head.
            response, _, _ = self.api("merge", f"repos/{self.a.repo}/pulls/{n}/merge",
                                      "--method", "PUT", "-f", "sha=" + resource["head_sha"],
                                      "-f", "merge_method=" + self.a.merge_method)
            if not response.get("merged"):
                raise Failure("GitHub did not merge PR: " + str(response.get("message")))
            return resource, lambda p: p["merged"] and p["state"] == "MERGED"
        if action.startswith("set:"):
            status_id = action.rsplit(":", 1)[1]
            response, _, rc = self.graphql("set-planning-status", SET_STATUS,
                                           "-f", "pr=" + before["id"],
                                           "-f", "status=" + status_id, check=False)
            if rc == -1 or response is None:
                raise Failure("Status mutation outcome uncertain; inspect raw files")
            if not isinstance(response, dict):
                raise Failure("Unexpected mutation response; inspect raw files")
            if response.get("errors"):
                raise CommandFailure("Native status mutation rejected; see raw response")
            if rc:
                raise Failure("Status mutation command failed; inspect raw files")
            result = (data_of(response).get("setPullRequestStatus") or {}).get("pullRequest")
            if not isinstance(result, dict) or result.get("id") != before["id"]:
                raise Failure("Status mutation did not return expected PR; inspect raw files")
            return resource, lambda p: True
        if action.startswith("request_review") or action == "remove_review_request":
            self.api(action, f"repos/{self.a.repo}/pulls/{n}/requested_reviewers",
                     "--method", "DELETE" if action == "remove_review_request" else "POST",
                     "-f", "reviewers[]=" + self.reviewer)
            return resource, lambda p: True
        event = {"review_comment": "COMMENT", "request_changes": "REQUEST_CHANGES", "approve": "APPROVE"}.get(action)
        if event:
            self.api(action, f"repos/{self.a.repo}/pulls/{n}/reviews", "--method", "POST",
                     "-f", "event=" + event, "-f", "body=Disposable planning-status test only.",
                     "-f", "commit_id=" + resource["head_sha"], reviewer=True)
            return resource, lambda p: True
        raise Failure("Unknown action: " + action)

    def observe(self, n, label, predicate, row):
        samples = []
        deadline = time.monotonic() + self.a.timeout
        matched_at = None
        while True:
            pr, path = self.read_pr(n, label + "-after")
            samples.append({"time": now(), "file": path, "pr": pr})
            row["samples"] = samples
            row["after_file"] = path
            row.update(flatten(pr, "after_"))
            row["changed_across_samples"] = len({signature(s["pr"]) for s in samples}) > 1
            self.report()
            if predicate(pr):
                if matched_at is None:
                    matched_at = len(samples)
                if len(samples) - matched_at + 1 >= self.a.samples:
                    return pr
            else:
                matched_at = None
            if time.monotonic() >= deadline:
                raise Failure("Observation window expired; inspect captured samples")
            time.sleep(self.a.interval)

    def step(self, row, resource, *, allow_rejection=False):
        case, action = row["case"], row["action"]
        row.update(result="running", started=now())
        self.report()
        print(f"[{case}] {action}", flush=True)
        before = None
        try:
            if resource:
                row["pr"] = resource["number"]
                before, path = self.read_pr(resource["number"], case + "-" + action + "-before")
                row["before_file"] = path
                row["before"] = before
                row.update(flatten(before, "before_"))
                self.report()
            resource, predicate = self.perform(case, action, resource, before)
            row["pr"] = resource["number"]
            self.observe(resource["number"], case + "-" + action, predicate, row)
            row["result"] = "observed"
        except CommandFailure as e:
            row.update(result="rejected" if allow_rejection else "failed", reason=str(e))
            if resource:
                try:
                    self.observe(resource["number"], case + "-" + action + "-failed", lambda p: True, row)
                except (Failure, KeyError, ValueError) as obs:
                    row["result"] = "failed"
                    row["reason"] += "; observation failed: " + str(obs)
        except (Failure, KeyError, ValueError) as e:
            row.update(result="failed", reason=str(e))
            if resource and "after_file" not in row:
                try:
                    self.observe(resource["number"], case + "-" + action + "-failed", lambda p: True, row)
                except (Failure, KeyError, ValueError) as obs:
                    row["reason"] += "; observation failed: " + str(obs)
        finally:
            row["finished"] = now()
            self.report()
        print(f"  {row['result']}: {row.get('before_status_name')} -> {row.get('after_status_name')}", flush=True)
        return resource, row["result"] in ("observed", "rejected")

    def run_case(self, case):
        rows = [r for r in self.rows if r["case"] == case]
        if case == "reviews" and not self.reviewer:
            for r in rows:
                r.update(result="skipped", reason="No distinct authorized GH_REVIEWER_TOKEN")
            self.report()
            return
        resource, proceed = None, True
        for row in rows:
            if not proceed:
                row.update(result="skipped", reason="Earlier dependent action failed")
                self.report()
                continue
            resource, proceed = self.step(row, resource, allow_rejection=row["action"].startswith("set:"))

    def manual_plan(self, case):
        if case == "manual-merged":
            return ["create_ready", "merge"] + [f"set:merged:{s['id']}" for s in self.catalog]
        draft = "draft" if case == "manual-draft" else "ready"
        # Each explicit mutation is tested starting from OPEN and CLOSED.
        return ["create_" + draft] + [
            action for s in self.catalog for action in
            (f"prepare:open:{s['id']}", f"set:open:{s['id']}",
             f"prepare:closed:{s['id']}", f"set:closed:{s['id']}")
        ]

    def run_manual(self, case):
        rows = [r for r in self.rows if r["case"] == case]
        resource, proceed = None, True
        for row in rows:
            if not proceed:
                row.update(result="skipped", reason="Earlier dependent action failed")
                self.report()
                continue
            if row["action"].startswith("prepare:"):
                row.update(result="running", started=now(), pr=resource["number"])
                self.report()
                try:
                    pr, path = self.read_pr(resource["number"], case + "-prepare")
                    row.update(before_file=path, before=pr, **flatten(pr, "before_"))
                    target = row["action"].split(":")[1].upper()
                    if pr["state"] != target:
                        self.guarded(resource, pr)
                        self.gh_pr("reopen" if target == "OPEN" else "close", resource["number"])
                    else:
                        row["reason"] = "Already in required lifecycle state; no write necessary"
                    self.observe(resource["number"], case + "-prepare", lambda p: p["state"] == target, row)
                    row["result"] = "observed"
                except (Failure, KeyError, ValueError) as e:
                    row.update(result="failed", reason=str(e))
                    proceed = False
                finally:
                    row["finished"] = now()
                    self.report()
                continue
            resource, proceed = self.step(row, resource, allow_rejection=row["action"].startswith("set:"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="GitHub.com OWNER/REPO; write access needed")
    parser.add_argument("--run", action="store_true", help="Actually create resources and run selected tests")
    parser.add_argument("--cases", nargs="+", choices=list(CORE) + EXTRA,
                        default=list(CORE), help="Select specific independent scenarios (default: four core cases)")
    parser.add_argument("--all", action="store_true", help="Include native status mutation matrix and optional reviews")
    parser.add_argument("--output", type=Path, default=Path("pr-status-results"))
    parser.add_argument("--samples", type=int, default=3, help="Minimum post-action samples after lifecycle condition is met")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between observations")
    parser.add_argument("--timeout", type=float, default=35.0, help="Observation window in seconds")
    parser.add_argument("--command-timeout", type=float, default=120.0, help="Per-command timeout in seconds")
    parser.add_argument("--merge-method", choices=["merge", "squash", "rebase"], default="merge")
    a = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", a.repo):
        parser.error("--repo must be OWNER/REPO")
    if a.samples < 1 or a.interval < 0 or a.timeout <= 0 or a.command_timeout <= 0:
        parser.error("invalid observation settings")
    if a.timeout < (a.samples - 1) * a.interval:
        parser.error("--timeout must cover the sample intervals")
    a.cases = list(dict.fromkeys(list(CORE) + EXTRA if a.all else a.cases))
    if not a.run:
        print("PLAN ONLY — no network calls or changes. Add --run to execute.")
        for case in a.cases:
            print(f"  {case}: " + (", ".join(CORE[case]) if case in CORE else
                ", ".join(REVIEW_STEPS) if case == "reviews" else
                "native status matrix (discovered dynamically; see --all)"))
        print("Writes: new status-lab/* refs and test PRs; merges only into new base refs.")
        return 0
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    folder = (a.output / run_id).resolve()
    (folder / "raw").mkdir(parents=True, exist_ok=False)
    lab = Lab(a, folder, run_id)
    write_json(folder / "run.json", {
        "repository": a.repo, "run_id": run_id, "started": now(), "cases": a.cases,
        "samples": a.samples, "interval": a.interval, "timeout": a.timeout,
        "merge_method": a.merge_method, "probe_query": PROBE, "catalog_query": CATALOG,
        "status_mutation": SET_STATUS,
    })
    for case in a.cases:
        if case in CORE:
            lab.add_plan(case, CORE[case])
        elif case == "reviews":
            lab.add_plan(case, REVIEW_STEPS)
        else:
            lab.add_plan(case, ["discover-status-catalog"])
    try:
        with tempfile.TemporaryDirectory(prefix="pr-status-lab-") as clone:
            lab.clone = clone
            lab.setup()
            for case in a.cases:
                if case.startswith("manual-"):
                    if lab.catalog:
                        lab.rows[:] = [r for r in lab.rows if r["case"] != case]
                        lab.add_plan(case, lab.manual_plan(case))
                    else:
                        for row in lab.rows:
                            if row["case"] == case:
                                row.update(result="skipped", reason="Native status catalog unavailable")
                        lab.report()
            for case in a.cases:
                if case.startswith("manual-"):
                    if lab.catalog:
                        lab.run_manual(case)
                else:
                    lab.run_case(case)
    except KeyboardInterrupt:
        print("Interrupted; all available evidence retained. Do not retry uncertain writes blindly.", file=sys.stderr)
        return 130
    except (Failure, KeyError, ValueError) as e:
        print(f"Experiment stopped: {e}", file=sys.stderr)
        return 1
    finally:
        lab.report()
        counts = {s: sum(r["result"] == s for r in lab.rows) for s in
                  ("observed", "rejected", "failed", "skipped", "pending", "running")}
        print("\nCoverage: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        print("Results:", folder)
        print("Remote test PRs/branches are retained; see resources.json. No automatic cleanup.")
    return 1 if any(r["result"] in ("failed", "pending", "running") for r in lab.rows) else 0


if __name__ == "__main__":
    sys.exit(main())
