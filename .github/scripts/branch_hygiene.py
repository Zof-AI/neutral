#!/usr/bin/env python3
"""Weekly branch hygiene: delete old scratch branches, report other stale ones."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

ALWAYS_KEEP = frozenset({"main", "dev", "scratch/pr-checks"})
SCRATCH_PREFIX = "scratch/"
SCRATCH_MAX_AGE = timedelta(days=14)
STALE_AGE = timedelta(days=30)
ISSUE_TITLE = "Stale branches"

BRANCHES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/heads/", first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        branchProtectionRule { id }
        associatedPullRequests(states: OPEN, first: 1) { totalCount }
        target {
          ... on Commit { committedDate author { user { login } } }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Branch:
    name: str
    last_commit: datetime | None
    author: str | None
    protected: bool
    has_open_pr: bool


@dataclass(frozen=True)
class Plan:
    delete: list[Branch]
    report: list[Branch]


def classify(branches: list[Branch], now: datetime) -> Plan:
    delete: list[Branch] = []
    report: list[Branch] = []
    for b in sorted(branches, key=lambda b: b.name):
        # A branch whose age we cannot read is kept, never deleted.
        if b.name in ALWAYS_KEEP or b.protected or b.has_open_pr or b.last_commit is None:
            continue
        age = now - b.last_commit
        if b.name.startswith(SCRATCH_PREFIX):
            if age >= SCRATCH_MAX_AGE:
                delete.append(b)
        elif age >= STALE_AGE:
            report.append(b)
    return Plan(delete=delete, report=report)


def issue_body(stale: list[Branch]) -> str:
    lines = [
        "Branches with no open PR and no commit in 30 days. Nothing here is deleted "
        "automatically: delete a branch or open a PR for it. This list is updated weekly "
        "by the branch-hygiene workflow and the issue closes when it is empty.",
        "",
        "| Branch | Last commit | Last author |",
        "| --- | --- | --- |",
    ]
    for b in stale:
        date = b.last_commit.date().isoformat() if b.last_commit else "unknown"
        author = f"`{b.author}`" if b.author else "unknown"
        lines.append(f"| `{b.name}` | {date} | {author} |")
    return "\n".join(lines) + "\n"


def parse_node(node: dict, protected_names: set[str]) -> Branch:
    target = node.get("target") or {}
    committed = target.get("committedDate")
    user = (target.get("author") or {}).get("user") or {}
    return Branch(
        name=node["name"],
        last_commit=datetime.fromisoformat(committed.replace("Z", "+00:00"))
        if committed
        else None,
        author=user.get("login"),
        protected=node.get("branchProtectionRule") is not None or node["name"] in protected_names,
        has_open_pr=(node.get("associatedPullRequests") or {}).get("totalCount", 1) > 0,
    )


def gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["gh", *args], input=stdin, check=True, capture_output=True, text=True
    ).stdout


def fetch_branches(repo: str) -> list[Branch]:
    owner, name = repo.split("/", 1)
    # REST "protected" also covers branches protected by rulesets.
    protected = {
        b["name"]
        for page in json.loads(
            gh(
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/branches?protected=true&per_page=100",
            )
        )
        for b in page
    }
    # Open PR heads from this repo are kept even if the ref lookup misses them.
    open_heads = {
        p["head"]["ref"]
        for page in json.loads(
            gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=open&per_page=100")
        )
        for p in page
    }
    branches: list[Branch] = []
    cursor: str | None = None
    while True:
        args = [
            "api",
            "graphql",
            "-f",
            f"query={BRANCHES_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
        ]
        if cursor:
            args += ["-F", f"cursor={cursor}"]
        refs = json.loads(gh(*args))["data"]["repository"]["refs"]
        for node in refs["nodes"]:
            b = parse_node(node, protected)
            if b.name in open_heads:
                b = Branch(b.name, b.last_commit, b.author, b.protected, True)
            branches.append(b)
        if not refs["pageInfo"]["hasNextPage"]:
            return branches
        cursor = refs["pageInfo"]["endCursor"]


def find_issue(repo: str) -> int | None:
    issues = json.loads(
        gh(
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--search",
            f'in:title "{ISSUE_TITLE}"',
            "--json",
            "number,title",
        )
    )
    for issue in issues:
        if issue["title"] == ISSUE_TITLE:
            return int(issue["number"])
    return None


def apply(repo: str, plan: Plan, dry_run: bool) -> None:
    prefix = "[dry-run] would " if dry_run else ""
    for b in plan.delete:
        print(f"{prefix}delete {b.name} (last commit {b.last_commit:%Y-%m-%d})")
        if not dry_run:
            gh(
                "api",
                "-X",
                "DELETE",
                f"repos/{repo}/git/refs/heads/{urllib.parse.quote(b.name, safe='/')}",
            )
    for b in plan.report:
        print(f"stale: {b.name} (last commit {b.last_commit:%Y-%m-%d}, {b.author or 'unknown'})")

    issue = find_issue(repo)
    if plan.report:
        body = issue_body(plan.report)
        if issue is None:
            print(f"{prefix}open issue '{ISSUE_TITLE}' with {len(plan.report)} branches")
            if not dry_run:
                gh(
                    "issue",
                    "create",
                    "--repo",
                    repo,
                    "--title",
                    ISSUE_TITLE,
                    "--body-file",
                    "-",
                    stdin=body,
                )
        else:
            print(f"{prefix}update issue #{issue} with {len(plan.report)} branches")
            if not dry_run:
                gh("issue", "edit", str(issue), "--repo", repo, "--body-file", "-", stdin=body)
    elif issue is not None:
        print(f"{prefix}close issue #{issue}: no stale branches")
        if not dry_run:
            gh(
                "issue",
                "close",
                str(issue),
                "--repo",
                repo,
                "--comment",
                "No stale branches left.",
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=False)
    parser.add_argument("--dry-run", choices=["true", "false"], default="true")
    args = parser.parse_args()
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY is required")
    plan = classify(fetch_branches(args.repo), datetime.now(UTC))
    apply(args.repo, plan, dry_run=args.dry_run == "true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
