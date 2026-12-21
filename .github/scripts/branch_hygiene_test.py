#!/usr/bin/env python3
"""Offline tests for branch_hygiene.py selection rules."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from datetime import UTC, datetime, timedelta

SCRIPT_PATH = pathlib.Path(__file__).with_name("branch_hygiene.py")
SPEC = importlib.util.spec_from_file_location("branch_hygiene", SCRIPT_PATH)
branch_hygiene = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = branch_hygiene
SPEC.loader.exec_module(branch_hygiene)

NOW = datetime(2026, 12, 21, tzinfo=UTC)


def branch(name: str, days_old: int | None, *, protected: bool = False, open_pr: bool = False):
    last = None if days_old is None else NOW - timedelta(days=days_old)
    return branch_hygiene.Branch(name, last, "dev-a", protected, open_pr)


def names(items) -> list[str]:
    return [b.name for b in items]


class ClassifyTest(unittest.TestCase):
    def plan(self, *branches):
        return branch_hygiene.classify(list(branches), NOW)

    def test_fixed_branches_never_touched(self) -> None:
        plan = self.plan(branch("main", 400), branch("dev", 400), branch("scratch/pr-checks", 400))
        self.assertEqual((plan.delete, plan.report), ([], []))

    def test_old_scratch_deleted_recent_scratch_kept(self) -> None:
        plan = self.plan(branch("scratch/a", 14), branch("scratch/b", 13), branch("scratch/c", 90))
        self.assertEqual(names(plan.delete), ["scratch/a", "scratch/c"])
        self.assertEqual(plan.report, [])

    def test_scratch_with_open_pr_or_protection_kept(self) -> None:
        plan = self.plan(
            branch("scratch/pr", 90, open_pr=True), branch("scratch/locked", 90, protected=True)
        )
        self.assertEqual((plan.delete, plan.report), ([], []))

    def test_old_work_branch_reported_not_deleted(self) -> None:
        plan = self.plan(branch("feat/old", 30), branch("fix/older", 200), branch("feat/new", 29))
        self.assertEqual(plan.delete, [])
        self.assertEqual(names(plan.report), ["feat/old", "fix/older"])

    def test_work_branch_with_open_pr_or_protection_kept(self) -> None:
        plan = self.plan(
            branch("feat/pr", 90, open_pr=True), branch("release/x", 90, protected=True)
        )
        self.assertEqual((plan.delete, plan.report), ([], []))

    def test_unknown_commit_date_kept(self) -> None:
        plan = self.plan(branch("scratch/unknown", None), branch("feat/unknown", None))
        self.assertEqual((plan.delete, plan.report), ([], []))

    def test_report_sorted_by_name(self) -> None:
        plan = self.plan(branch("zeta", 60), branch("alpha", 60))
        self.assertEqual(names(plan.report), ["alpha", "zeta"])


class ParseNodeTest(unittest.TestCase):
    def node(self, **overrides):
        node = {
            "name": "feat/x",
            "branchProtectionRule": None,
            "associatedPullRequests": {"totalCount": 0},
            "target": {
                "committedDate": "2026-11-01T10:00:00Z",
                "author": {"user": {"login": "dev-a"}},
            },
        }
        node.update(overrides)
        return node

    def test_parses_fields(self) -> None:
        b = branch_hygiene.parse_node(self.node(), set())
        self.assertEqual(b.last_commit, datetime(2026, 11, 1, 10, tzinfo=UTC))
        self.assertEqual(b.author, "dev-a")
        self.assertFalse(b.protected)
        self.assertFalse(b.has_open_pr)

    def test_ruleset_protection_from_rest_list(self) -> None:
        self.assertTrue(branch_hygiene.parse_node(self.node(), {"feat/x"}).protected)

    def test_missing_pr_info_counts_as_open(self) -> None:
        self.assertTrue(
            branch_hygiene.parse_node(self.node(associatedPullRequests=None), set()).has_open_pr
        )

    def test_non_commit_target_has_no_date(self) -> None:
        b = branch_hygiene.parse_node(self.node(target={}), set())
        self.assertIsNone(b.last_commit)
        self.assertIsNone(b.author)


class IssueBodyTest(unittest.TestCase):
    def test_lists_name_date_author(self) -> None:
        body = branch_hygiene.issue_body([branch("feat/old", 40)])
        self.assertIn("| `feat/old` | 2026-11-11 | `dev-a` |", body)


if __name__ == "__main__":
    unittest.main()
