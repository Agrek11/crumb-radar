import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import consolidate
import score
from consolidate import (
    RETAIN_DAYS,
    build_dashboard,
    consolidate as merge_records,
    load_state,
    main,
    status_from_issue,
)
from scoring.base import issue_fingerprint
from scoring.fake import FakeIssueScorer
from scoring.pipeline import score_issues

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def make_issue(issue_id="acme/project#1", **overrides):
    number = int(issue_id.split("#")[1])
    data = {
        "issue_id": issue_id,
        "repo": "acme/project",
        "number": number,
        "title": f"Issue {number}",
        "url": f"https://github.com/acme/project/issues/{number}",
        "labels": ["bug"],
        "signals": {"inactivity_days": 10},
        "comment_count": 2,
        "state": "open",
        "closed_at": None,
        "linked_prs": [],
    }
    data.update(overrides)
    return data


def make_score(issue_id="acme/project#1", **overrides):
    number = int(issue_id.split("#")[1])
    record = {
        "issue_id": issue_id,
        "repo": "acme/project",
        "number": number,
        "title": f"Issue {number}",
        "url": f"https://github.com/acme/project/issues/{number}",
        "scores": {
            "backend_fit": {"score": 8, "rationale": "backend", "evidence": ["Issue 1"]},
            "actionability": {"score": 8, "rationale": "clear", "evidence": ["Issue 1"]},
            "war_dogs": {"score": 8, "rationale": "neglected", "evidence": ["Issue 1"]},
            "mergeability": {"score": 8, "rationale": "small", "evidence": ["Issue 1"]},
        },
        "total": 80.0,
        "surfaced": True,
        "effort": "systems",
        "why_crumb": "Neglected backend defect.",
        "needs_gpu": False,
        "gpu_notes": "",
        "red_flags": [],
        "provider": "fake",
        "model": "fake-1",
        "rubric_version": 1,
        "scored_at": NOW.isoformat(),
        "fingerprint": "fingerprint-1",
        "status": "scored",
    }
    record.update(overrides)
    return record


def make_state(*records):
    return {"schema_version": 1, "issues": list(records)}


class StatusTests(unittest.TestCase):
    def test_closed_issue(self):
        self.assertEqual(status_from_issue(make_issue(state="closed")), "closed")

    def test_missing_issue(self):
        self.assertEqual(status_from_issue(make_issue(missing_from_github=True)), "missing")

    def test_hard_exclusions_map_to_statuses(self):
        cases = {
            "has_assignee": "assigned",
            "issue_locked": "locked",
            "has_open_linked_pr": "linked_pr",
            "resolved_by_merged_pr": "merged_pr",
        }
        for reason, expected in cases.items():
            issue = make_issue(lifecycle_exclusion_reasons=[reason])
            self.assertEqual(status_from_issue(issue), expected)

    def test_open_issue(self):
        self.assertEqual(status_from_issue(make_issue()), "open")


class MergeTests(unittest.TestCase):
    def test_new_issue_is_added_with_score(self):
        discovery = {"eligible_new_issues": [make_issue()]}
        scores = {"results": [make_score()]}
        state, dashboard = merge_records(discovery, scores, make_state(), now=NOW)
        record = state["issues"][0]
        self.assertEqual(record["status"], "open")
        self.assertEqual(record["first_seen"], NOW.isoformat())
        self.assertEqual(record["total"], 80.0)
        self.assertTrue(record["surfaced"])
        self.assertEqual(dashboard["count"], 1)

    def test_existing_metadata_is_updated_but_first_seen_kept(self):
        old = consolidate._new_record(make_issue(title="Old title"), "2026-01-01T00:00:00+00:00")
        discovery = {"eligible_new_issues": [make_issue(title="New title")]}
        state, _ = merge_records(discovery, {}, make_state(old), now=NOW)
        record = state["issues"][0]
        self.assertEqual(record["title"], "New title")
        self.assertEqual(record["first_seen"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(record["last_seen"], NOW.isoformat())

    def test_refreshed_closed_issue_uses_github_closed_at(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        tracked["status"] = "closed"
        tracked["closed_at"] = "2026-12-10T00:00:00+00:00"
        refreshed = make_issue(state="closed", closed_at="2026-12-12T00:00:00+00:00")
        state, _ = merge_records(
            {"refreshed_existing_issues": [refreshed]}, {}, make_state(tracked), now=NOW
        )
        self.assertEqual(state["issues"][0]["closed_at"], "2026-12-12T00:00:00+00:00")

    def test_reopened_issue_clears_closed_at(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        tracked["status"] = "closed"
        tracked["closed_at"] = "2026-12-01T00:00:00+00:00"
        state, _ = merge_records(
            {"refreshed_existing_issues": [make_issue()]}, {}, make_state(tracked), now=NOW
        )
        self.assertEqual(state["issues"][0]["status"], "open")
        self.assertIsNone(state["issues"][0]["closed_at"])

    def test_refresh_attaches_retried_score(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        tracked.update({"status": "open", "scoring_status": "error", "scoring_attempts": 1})
        discovery = {"refreshed_existing_issues": [make_issue()]}
        scores = {"results": [make_score()]}
        state, dashboard = merge_records(discovery, scores, make_state(tracked), now=NOW)
        record = state["issues"][0]
        self.assertEqual(record["scoring_status"], "scored")
        self.assertEqual(record["total"], 80.0)
        self.assertNotIn("scoring_attempts", record)
        self.assertEqual(dashboard["pending"], 0)

    def test_failed_retry_increments_attempts(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        tracked.update({"status": "open", "scoring_status": "error", "scoring_attempts": 1})
        discovery = {"refreshed_existing_issues": [make_issue()]}
        scores = {"results": [{
            "issue_id": "acme/project#1", "status": "error", "error": "rate limited",
        }]}
        state, _ = merge_records(discovery, scores, make_state(tracked), now=NOW)
        record = state["issues"][0]
        self.assertEqual(record["scoring_status"], "error")
        self.assertEqual(record["scoring_attempts"], 2)
        self.assertEqual(record["scoring_error"], "rate limited")

    def test_exclusion_updates_only_tracked_issues(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        discovery = {
            "excluded_issues": [
                {"issue_id": "acme/project#1", "reasons": ["has_assignee"]},
                {"issue_id": "acme/project#99", "reasons": ["has_assignee"]},
            ]
        }
        state, _ = merge_records(discovery, {}, make_state(tracked), now=NOW)
        self.assertEqual(len(state["issues"]), 1)
        self.assertEqual(state["issues"][0]["status"], "assigned")

    def test_scoring_error_keeps_previous_score(self):
        tracked = consolidate._new_record(make_issue(), "2026-01-01T00:00:00+00:00")
        tracked.update({"total": 80.0, "surfaced": True, "scores": {"backend_fit": {}}})
        discovery = {"eligible_new_issues": [make_issue()]}
        scores = {"results": [{
            "issue_id": "acme/project#1", "status": "error", "error": "boom",
        }]}
        state, dashboard = merge_records(discovery, scores, make_state(tracked), now=NOW)
        record = state["issues"][0]
        self.assertEqual(record["total"], 80.0)
        self.assertTrue(record["surfaced"])
        self.assertEqual(record["scoring_status"], "error")
        self.assertEqual(record["scoring_error"], "boom")


class RetentionTests(unittest.TestCase):
    def closed_record(self, issue_id, days_ago):
        record = consolidate._new_record(make_issue(issue_id), "2026-01-01T00:00:00+00:00")
        record["status"] = "closed"
        record["closed_at"] = (NOW - timedelta(days=days_ago)).isoformat()
        return record

    def test_closed_issue_dropped_at_retention_boundary(self):
        kept = consolidate.apply_retention(
            {"a": self.closed_record("acme/project#1", RETAIN_DAYS)}, NOW
        )
        self.assertEqual(kept, {})

    def test_closed_issue_kept_before_retention(self):
        kept = consolidate.apply_retention(
            {"a": self.closed_record("acme/project#1", RETAIN_DAYS - 1)}, NOW
        )
        self.assertEqual(len(kept), 1)

    def test_old_open_issue_never_expires(self):
        tracked = consolidate._new_record(make_issue(), "2025-01-01T00:00:00+00:00")
        tracked["last_seen"] = "2025-01-01T00:00:00+00:00"
        self.assertEqual(len(consolidate.apply_retention({"a": tracked}, NOW)), 1)


class DashboardTests(unittest.TestCase):
    def records(self):
        surfaced = consolidate._new_record(make_issue("acme/project#1"), "2026-01-01T00:00:00+00:00")
        surfaced.update({"surfaced": True, "total": 80.0})
        near_miss = consolidate._new_record(make_issue("acme/project#2"), "2026-01-01T00:00:00+00:00")
        near_miss.update({"surfaced": False, "total": 60.0})
        closed = consolidate._new_record(make_issue("acme/project#3"), "2026-01-01T00:00:00+00:00")
        closed.update({"status": "closed", "closed_at": NOW.isoformat(), "total": 90.0})
        return {"1": surfaced, "2": near_miss, "3": closed}

    def test_dashboard_includes_surfaced_and_terminal_only(self):
        dashboard = build_dashboard(self.records(), NOW)
        ids = [item["issue_id"] for item in dashboard["issues"]]
        self.assertEqual(ids, ["acme/project#3", "acme/project#1"])

    def test_dashboard_is_ranked_by_total(self):
        dashboard = build_dashboard(self.records(), NOW)
        totals = [item["total"] for item in dashboard["issues"]]
        self.assertEqual(totals, sorted(totals, reverse=True))

    def test_dashboard_records_are_trimmed(self):
        dashboard = build_dashboard(self.records(), NOW)
        self.assertNotIn("fingerprint", dashboard["issues"][0])
        self.assertNotIn("signals", dashboard["issues"][0])

    def test_dashboard_counts_pending_open_issues(self):
        pending = consolidate._new_record(make_issue("acme/project#5"), NOW.isoformat())
        pending["scoring_status"] = "error"
        pending["scoring_attempts"] = 1
        surfaced = consolidate._new_record(make_issue("acme/project#6"), NOW.isoformat())
        surfaced.update({"surfaced": True, "scoring_status": "scored", "total": 80.0})
        dashboard = build_dashboard({"a": pending, "b": surfaced}, NOW)
        self.assertEqual(dashboard["pending"], 1)
        self.assertEqual(dashboard["count"], 1)

    def test_dashboard_exposes_fields_used_by_ui(self):
        record = consolidate._new_record(make_issue("acme/project#4"), NOW.isoformat())
        record.update(
            {
                "surfaced": True,
                "total": 82.0,
                "scores": {
                    "backend_fit": {"score": 8, "rationale": "r", "evidence": ["e"]},
                    "actionability": {"score": 7, "rationale": "r", "evidence": []},
                    "war_dogs": {"score": 9, "rationale": "r", "evidence": []},
                    "mergeability": {"score": 8, "rationale": "r", "evidence": []},
                },
                "effort": "systems",
                "why_crumb": "why",
                "needs_gpu": False,
                "gpu_notes": "",
                "red_flags": [],
            }
        )
        dashboard = build_dashboard({"x": record}, NOW)
        item = dashboard["issues"][0]
        self.assertIn("pending", dashboard)
        for key in (
            "issue_id", "repo", "number", "title", "url", "status", "total",
            "scores", "effort", "why_crumb", "needs_gpu", "gpu_notes",
            "red_flags", "first_seen", "last_seen", "closed_at",
        ):
            self.assertIn(key, item)
        for dimension in ("backend_fit", "actionability", "war_dogs", "mergeability"):
            self.assertEqual(
                set(item["scores"][dimension]), {"score", "rationale", "evidence"}
            )


class CapTests(unittest.TestCase):
    def test_cap_evicts_terminal_issues_first(self):
        records = {}
        for index in range(3):
            record = consolidate._new_record(make_issue(f"acme/project#{index + 1}"), NOW.isoformat())
            record.update({"status": "closed", "closed_at": NOW.isoformat(), "total": 80.0})
            records[str(index)] = record
        open_record = consolidate._new_record(make_issue("acme/project#99"), NOW.isoformat())
        open_record.update({"status": "open", "total": 60.0})
        records["open"] = open_record
        capped = consolidate.enforce_cap(records, cap=2)
        self.assertEqual(len(capped), 2)
        self.assertIn("open", capped)


class StateTests(unittest.TestCase):
    def test_missing_state_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            state = load_state(Path(directory) / "missing.json")
        self.assertEqual(state["issues"], [])

    def test_corrupt_state_fails_loudly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("[]")
            with self.assertRaisesRegex(ValueError, "issues"):
                load_state(path)


class CliTests(unittest.TestCase):
    def test_end_to_end_writes_state_and_dashboard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "discovery.json").write_text(json.dumps({
                "eligible_new_issues": [make_issue()],
            }))
            (root / "scores.json").write_text(json.dumps({"results": [make_score()]}))
            argv = [
                "consolidate.py",
                "--discovery", str(root / "discovery.json"),
                "--scores", str(root / "scores.json"),
                "--state", str(root / "state.json"),
                "--data", str(root / "docs" / "data.json"),
            ]
            with patch.object(sys, "argv", argv), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = main()
            self.assertEqual(code, 0)
            state = json.loads((root / "state.json").read_text())
            dashboard = json.loads((root / "docs" / "data.json").read_text())
        self.assertEqual(len(state["issues"]), 1)
        self.assertEqual(dashboard["count"], 1)

    def test_missing_discovery_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argv = [
                "consolidate.py",
                "--discovery", str(root / "missing.json"),
                "--state", str(root / "state.json"),
                "--data", str(root / "data.json"),
            ]
            with patch.object(sys, "argv", argv), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = main()
        self.assertEqual(code, 1)


class ScoreStateReuseTests(unittest.TestCase):
    def test_state_scores_feed_the_cache(self):
        existing = make_score()
        existing["scoring_status"] = "scored"
        existing["last_scored_at"] = existing["scored_at"]
        issue = make_issue()
        existing["fingerprint"] = issue_fingerprint(issue, "fake", "fake-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps(make_state(existing)))
            cached = score.load_state_scores(path)
        self.assertEqual(cached[0]["status"], "scored")
        self.assertEqual(cached[0]["total"], 80.0)

        scorer = FakeIssueScorer()

        class CountingScorer:
            provider = "fake"
            model = "fake-1"

            def __init__(self):
                self.calls = 0

            def score(self, item):
                self.calls += 1
                return scorer.score(item)

        counting = CountingScorer()
        results = score_issues([issue], counting, existing=cached, now=NOW)
        self.assertEqual(counting.calls, 0)
        self.assertEqual(results[0]["total"], 80.0)


if __name__ == "__main__":
    unittest.main()
