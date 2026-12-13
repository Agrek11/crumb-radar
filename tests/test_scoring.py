import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import scan
import score
from scoring.base import ScoringError, extract_json_object, issue_fingerprint
from scoring.fake import FakeIssueScorer
from scoring.pipeline import score_issues
from scoring.validation import build_score_result

FIXED_NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


def make_issue(**overrides):
    issue = {
        "issue_id": "acme/project#42",
        "repo": "acme/project",
        "number": 42,
        "title": "Intermittent cache accounting bug",
        "url": "https://github.com/acme/project/issues/42",
        "body": "Under load the cache accounting drifts and memory is never reclaimed.",
        "labels": ["bug"],
        "signals": {"inactivity_days": 120},
        "comment_count": 3,
        "linked_prs": [],
    }
    issue.update(overrides)
    return issue


def make_draft(scores=None, **overrides):
    values = {"backend_fit": 7, "actionability": 9, "war_dogs": 7, "mergeability": 7}
    values.update(scores or {})
    draft = {
        name: {
            "score": value,
            "rationale": f"{name} rationale",
            "evidence": ["Intermittent cache accounting bug"],
        }
        for name, value in values.items()
    }
    draft.update({
        "effort": "systems",
        "why_crumb": "Neglected backend defect with production impact.",
        "needs_gpu": False,
        "gpu_notes": "",
        "red_flags": [],
    })
    draft.update(overrides)
    return draft


def build(issue=None, draft=None):
    return build_score_result(
        issue or make_issue(),
        draft if draft is not None else make_draft(),
        provider="fake",
        model="fake-1",
        rubric_version=1,
        scored_at=FIXED_NOW.isoformat(),
        fingerprint="fingerprint",
    )


class ScoringValidationTests(unittest.TestCase):
    def test_total_is_computed_from_dimensions(self):
        result = build()
        self.assertEqual(result.total, 75.0)

    def test_total_in_draft_is_ignored(self):
        draft = make_draft(total=100)
        self.assertEqual(build(draft=draft).total, 75.0)

    def test_threshold_is_inclusive(self):
        self.assertTrue(build().surfaced)

    def test_total_below_threshold_is_not_surfaced(self):
        result = build(draft=make_draft({"mergeability": 6}))
        self.assertEqual(result.total, 73.0)
        self.assertFalse(result.surfaced)

    def test_backend_fit_gate_blocks_high_totals(self):
        result = build(draft=make_draft({"backend_fit": 5, "actionability": 10,
                                        "war_dogs": 10, "mergeability": 10}))
        self.assertEqual(result.total, 82.5)
        self.assertFalse(result.surfaced)

    def test_score_above_ten_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "backend_fit.score"):
            build(draft=make_draft({"backend_fit": 11}))

    def test_negative_score_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "actionability.score"):
            build(draft=make_draft({"actionability": -1}))

    def test_boolean_score_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "war_dogs.score"):
            build(draft=make_draft({"war_dogs": True}))

    def test_missing_dimension_is_rejected(self):
        draft = make_draft()
        draft.pop("mergeability")
        with self.assertRaisesRegex(ScoringError, "mergeability"):
            build(draft=draft)

    def test_invalid_effort_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "effort"):
            build(draft=make_draft(effort="epic"))

    def test_evidence_must_come_from_the_issue(self):
        draft = make_draft()
        draft["war_dogs"]["evidence"] = ["A quote that does not exist anywhere"]
        with self.assertRaisesRegex(ScoringError, "evidence quote not found"):
            build(draft=draft)

    def test_evidence_matching_ignores_case_and_whitespace(self):
        draft = make_draft()
        draft["war_dogs"]["evidence"] = ["INTERMITTENT   cache accounting bug"]
        self.assertEqual(build(draft=draft).war_dogs.score, 7)

    def test_red_flags_must_be_a_list(self):
        with self.assertRaisesRegex(ScoringError, "red_flags"):
            build(draft=make_draft(red_flags="nope"))

    def test_needs_gpu_is_independent_of_effort(self):
        draft = make_draft(needs_gpu=True, gpu_notes="Requires an A100 to reproduce")
        result = build(draft=draft)
        self.assertTrue(result.needs_gpu)
        self.assertEqual(result.effort, "systems")
        self.assertTrue(result.surfaced)


class JsonExtractionTests(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(extract_json_object('{"a": 1}'), {"a": 1})

    def test_fenced_object(self):
        text = '```json\n{"a": 1}\n```'
        self.assertEqual(extract_json_object(text), {"a": 1})

    def test_object_surrounded_by_prose(self):
        text = 'Here is the score:\n{"a": 1}\nHope that helps.'
        self.assertEqual(extract_json_object(text), {"a": 1})

    def test_non_object_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "must be an object"):
            extract_json_object("[1, 2]")

    def test_invalid_json_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "did not contain a JSON object"):
            extract_json_object("no json here")

    def test_empty_response_is_rejected(self):
        with self.assertRaisesRegex(ScoringError, "empty response"):
            extract_json_object("   ")


class FakeScorer:
    provider = "fake"
    model = "fake-1"

    def __init__(self, failures=0):
        self.failures = failures
        self.calls = 0
        self.delegate = FakeIssueScorer()

    def score(self, issue):
        self.calls += 1
        if self.calls <= self.failures:
            raise ScoringError("provider unavailable")
        return self.delegate.score(issue)


class ScoringPipelineTests(unittest.TestCase):
    def test_fake_scorer_produces_surfaced_record(self):
        results = score_issues([make_issue()], FakeIssueScorer(), now=FIXED_NOW)
        record = results[0]
        self.assertEqual(record["status"], "scored")
        self.assertEqual(record["total"], 80.0)
        self.assertTrue(record["surfaced"])
        self.assertEqual(record["scores"]["backend_fit"]["score"], 8)

    def test_retries_once_then_succeeds(self):
        scorer = FakeScorer(failures=1)
        results = score_issues([make_issue()], scorer, max_attempts=2, now=FIXED_NOW)
        self.assertEqual(scorer.calls, 2)
        self.assertEqual(results[0]["status"], "scored")

    def test_fails_open_with_error_record(self):
        scorer = FakeScorer(failures=99)
        results = score_issues([make_issue()], scorer, max_attempts=2, now=FIXED_NOW)
        self.assertEqual(scorer.calls, 2)
        self.assertEqual(results[0]["status"], "error")
        self.assertIsNone(results[0]["total"])
        self.assertFalse(results[0]["surfaced"])
        self.assertEqual(results[0]["attempts"], 2)

    def test_unchanged_issue_is_reused(self):
        scorer = FakeScorer()
        first = score_issues([make_issue()], scorer, now=FIXED_NOW)
        second = score_issues([make_issue()], scorer, existing=first, now=FIXED_NOW)
        self.assertEqual(scorer.calls, 1)
        self.assertEqual(first, second)

    def test_changed_body_is_rescored(self):
        scorer = FakeScorer()
        first = score_issues([make_issue()], scorer, now=FIXED_NOW)
        changed = make_issue(body="A completely different failure mode with new logs.")
        score_issues([changed], scorer, existing=first, now=FIXED_NOW)
        self.assertEqual(scorer.calls, 2)

    def test_error_records_are_retried_from_cache(self):
        scorer = FakeScorer(failures=2)
        first = score_issues([make_issue()], scorer, max_attempts=2, now=FIXED_NOW)
        self.assertEqual(first[0]["status"], "error")
        second = score_issues([make_issue()], scorer, existing=first, now=FIXED_NOW)
        self.assertEqual(second[0]["status"], "scored")
        self.assertEqual(scorer.calls, 3)

    def test_fingerprint_changes_with_model(self):
        issue = make_issue()
        self.assertNotEqual(
            issue_fingerprint(issue, "fake", "fake-1", 1),
            issue_fingerprint(issue, "fake", "fake-2", 1),
        )


class ConfigTests(unittest.TestCase):
    def write_config(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "repos.yaml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_scoring_disabled_by_default(self):
        path = self.write_config("repositories: []\n")
        settings = score.load_config(path)["scoring"]
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["options"], {})

    def test_disabled_scoring_keeps_options_for_workflow_override(self):
        path = self.write_config(
            "repositories: []\n"
            "scoring:\n"
            "  enabled: false\n"
            "  provider: openai_compatible\n"
            "  options:\n"
            "    model: gpt-4.1-mini\n"
        )
        settings = score.load_config(path)["scoring"]
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["options"]["model"], "gpt-4.1-mini")

    def test_scoring_options_are_loaded(self):
        path = self.write_config(
            "repositories: []\n"
            "scoring:\n"
            "  enabled: true\n"
            "  provider: fake\n"
            "  options:\n"
            "    model: fake-2\n"
        )
        settings = score.load_config(path)["scoring"]
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["provider"], "fake")
        self.assertEqual(settings["options"]["model"], "fake-2")

    def test_repo_descriptions_are_loaded(self):
        path = self.write_config(
            "repositories:\n"
            "  - owner/plain\n"
            "  - repo: owner/described\n"
            "    description: A realtime inference server.\n"
        )
        self.assertEqual(
            score.load_config(path)["descriptions"],
            {"owner/described": "A realtime inference server."},
        )

    def test_scanner_accepts_described_entries(self):
        path = self.write_config(
            "repositories:\n"
            "  - owner/plain\n"
            "  - repo: owner/described\n"
            "    description: A realtime inference server.\n"
        )
        self.assertEqual(scan.load_config(path), ["owner/plain", "owner/described"])

    def test_scanner_rejects_invalid_entries(self):
        path = self.write_config("repositories:\n  - repo: bad/name/format\n")
        with self.assertRaisesRegex(ValueError, "owner/name"):
            scan.load_config(path)


class ScoreCliTests(unittest.TestCase):
    def test_end_to_end_with_fake_provider(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        discovery = root / "discovery.json"
        discovery.write_text(json.dumps({"eligible_new_issues": [make_issue()]}))
        config = root / "repos.yaml"
        config.write_text("repositories: []\n", encoding="utf-8")
        output = root / "scores.json"

        argv = [
            "score.py", "--provider", "fake",
            "--input", str(discovery), "--output", str(output),
            "--config", str(config),
        ]
        with patch.object(sys, "argv", argv), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = score.main()

        self.assertEqual(code, 0)
        payload = json.loads(output.read_text())
        self.assertEqual(payload["scorer"]["provider"], "fake")
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["status"], "scored")


if __name__ == "__main__":
    unittest.main()
