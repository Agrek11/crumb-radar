import unittest
from datetime import datetime, timezone

from scan import exclusion_reasons, issue_record


class FilterTests(unittest.TestCase):
    def base_issue(self):
        return {
            "id": "I_kwDO123", "number": 42,
            "title": "Intermittent cache accounting bug",
            "url": "https://github.com/acme/project/issues/42",
            "body": "A sufficiently detailed issue body describing an intermittent backend failure.",
            "state": "OPEN", "locked": False,
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z", "closedAt": None,
            "comments": {"totalCount": 16},
            "assignees": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "labels": {"nodes": [{"name": "bug"}], "pageInfo": {"hasNextPage": False}},
            "timelineItems": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        }

    def record(self, raw=None):
        return issue_record(
            "acme/project", raw or self.base_issue(),
            datetime(2026, 12, 12, tzinfo=timezone.utc)
        )

    def test_old_issue_is_retained_and_flagged(self):
        issue = self.record()
        self.assertTrue(issue["signals"]["inactive_over_90_days"])
        self.assertEqual(exclusion_reasons(issue), [])

    def test_high_comment_count_is_soft_signal(self):
        issue = self.record()
        self.assertTrue(issue["signals"]["high_comment_count"])
        self.assertEqual(exclusion_reasons(issue), [])

    def test_short_body_is_soft_signal(self):
        raw = self.base_issue()
        raw["body"] = "short"
        issue = self.record(raw)
        self.assertTrue(issue["signals"]["short_body"])
        self.assertEqual(exclusion_reasons(issue), [])

    def test_assignee_is_hard_exclusion(self):
        raw = self.base_issue()
        raw["assignees"]["nodes"] = [{"login": "octocat"}]
        self.assertIn("has_assignee", exclusion_reasons(self.record(raw)))

    def test_locked_is_hard_exclusion(self):
        raw = self.base_issue()
        raw["locked"] = True
        self.assertIn("issue_locked", exclusion_reasons(self.record(raw)))

    def test_open_linked_pr_is_hard_exclusion(self):
        raw = self.base_issue()
        raw["timelineItems"]["nodes"] = [{
            "willCloseTarget": False,
            "source": {"number": 9, "url": "https://github.com/acme/project/pull/9",
                       "state": "OPEN", "mergedAt": None},
        }]
        self.assertIn("has_open_linked_pr", exclusion_reasons(self.record(raw)))

    def test_merged_closing_pr_is_hard_exclusion(self):
        raw = self.base_issue()
        raw["timelineItems"]["nodes"] = [{
            "willCloseTarget": True,
            "source": {"number": 9, "url": "https://github.com/acme/project/pull/9",
                       "state": "CLOSED", "mergedAt": "2026-02-01T00:00:00Z"},
        }]
        self.assertIn("resolved_by_merged_pr", exclusion_reasons(self.record(raw)))

    def test_closed_unmerged_pr_is_retained(self):
        raw = self.base_issue()
        raw["timelineItems"]["nodes"] = [{
            "willCloseTarget": True,
            "source": {"number": 9, "url": "https://github.com/acme/project/pull/9",
                       "state": "CLOSED", "mergedAt": None},
        }]
        self.assertEqual(exclusion_reasons(self.record(raw)), [])

    def test_positive_labels_are_signals(self):
        raw = self.base_issue()
        raw["labels"]["nodes"] = [{"name": "help wanted"}, {"name": "good first issue"}]
        signals = self.record(raw)["signals"]
        self.assertTrue(signals["help_wanted"])
        self.assertTrue(signals["good_first_issue"])


if __name__ == "__main__":
    unittest.main()
