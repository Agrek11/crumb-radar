import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import scan
import score
from scoring.base import ScoringError, extract_json_object, issue_fingerprint
from scoring.fake import FakeIssueScorer
from scoring.pipeline import score_issues
from scoring.providers.openai_compatible import OpenAICompatibleScorer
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

    def test_evidence_trims_added_terminal_punctuation(self):
        draft = make_draft()
        draft["war_dogs"]["evidence"] = ["Intermittent cache accounting bug."]
        result = build(draft=draft)
        self.assertEqual(result.war_dogs.evidence,
                         ("Intermittent cache accounting bug",))

    def test_evidence_ellipsis_keeps_longest_verbatim_fragment(self):
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "Under load ... memory is never reclaimed"
        ]
        result = build(draft=draft)
        self.assertEqual(result.war_dogs.evidence,
                         ("memory is never reclaimed",))

    def test_evidence_ignores_inline_code_formatting(self):
        body = ("`enqueue_io_context` returns `-ECANCELED` when the 4096-slot "
                "ring is full (spdk.cpp:962).")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "enqueue_io_context returns -ECANCELED when the 4096-slot ring is full"
        ]
        result = build(issue=issue, draft=draft)
        self.assertEqual(result.war_dogs.evidence, (
            "enqueue_io_context` returns `-ECANCELED` when the 4096-slot ring is full",
        ))

    def test_evidence_ignores_link_markdown(self):
        body = ("Could the community provide guidance on integrating vLLM's "
                "[preload feature](https://docs.vllm.ai/features/preload/) with "
                "InferenceService?")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "integrating vLLM's preload feature with InferenceService"
        ]
        result = build(issue=issue, draft=draft)
        self.assertIn("[preload feature](https://docs.vllm.ai/features/preload/)",
                      result.war_dogs.evidence[0])

    def test_evidence_ignores_table_and_emphasis_markdown(self):
        body = ("| **Drafts so far** | #5140 (flow-control clock), "
                "#5249 (host in the context: clock and deadlines). |")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "Drafts so far: #5140 (flow-control clock), #5249"
        ]
        result = build(issue=issue, draft=draft)
        self.assertTrue(result.war_dogs.evidence[0].startswith("Drafts so far"))

    def test_evidence_ignores_code_fences_and_list_bullets(self):
        body = ("The execution fails with:\n\n```text\nKeyError: 'outputs'\n```\n\n"
                "Setup:\n\n- publisher → local SFU → subscriber\n")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "The execution fails with: KeyError: 'outputs'",
            "Setup: publisher → local SFU → subscriber",
        ]
        result = build(issue=issue, draft=draft)
        self.assertEqual(len(result.war_dogs.evidence), 2)
        self.assertIn("```text", result.war_dogs.evidence[0])

    def test_evidence_keeps_longest_verified_prefix_when_passages_are_joined(self):
        body = ("Two things we hit:\n"
                "- Capture axes should be listed largest first: smallest first grew it.\n"
                "- Encoder graph memory is not subtracted from the KV cache budget.\n")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "Two things we hit: Capture axes should be listed largest first, "
            "Encoder graph memory is not subtracted"
        ]
        result = build(issue=issue, draft=draft)
        self.assertEqual(
            result.war_dogs.evidence,
            ("Two things we hit:\n- Capture axes should be listed largest first",),
        )

    def test_evidence_ignores_inline_numbered_list_markers(self):
        body = ("Two questions:\n\n1. Is the fork affected by these advisories?\n"
                "2. If so, could a patch release be cut?\n")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "Two questions: 1. Is the fork affected by these advisories?"
        ]
        result = build(issue=issue, draft=draft)
        self.assertIn("1. Is the fork affected", result.war_dogs.evidence[0])

    def test_evidence_ignores_html_tags(self):
        body = ("<details><summary>The output of <code>python collect_env.py"
                "</code></summary>\n\nmore\n</details>")
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "The output of python collect_env.py"
        ]
        result = build(issue=issue, draft=draft)
        self.assertIn("The output of", result.war_dogs.evidence[0])

    def test_evidence_inside_parentheses_still_matches(self):
        body = "PPO on a T4 (torch 2.14.1, ~44M parameters, minibatch 150) was slow."
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [
            "torch 2.14.1, ~44M parameters, minibatch 150"
        ]
        result = build(issue=issue, draft=draft)
        self.assertEqual(result.war_dogs.evidence,
                         ("torch 2.14.1, ~44M parameters, minibatch 150",))

    def test_long_evidence_is_trimmed_instead_of_rejected(self):
        body = "word " * 200
        issue = make_issue(body=body)
        draft = make_draft()
        draft["war_dogs"]["evidence"] = [body]
        result = build(issue=issue, draft=draft)
        self.assertLessEqual(len(result.war_dogs.evidence[0]), 400)

    def test_evidence_still_rejects_paraphrase(self):
        draft = make_draft()
        draft["war_dogs"]["evidence"] = ["Memory leaks happen under heavy traffic"]
        with self.assertRaisesRegex(ScoringError, "evidence quote not found"):
            build(draft=draft)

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

    def test_retry_settings_default_to_small_limits(self):
        path = self.write_config("repositories: []\n")
        settings = score.load_config(path)["scoring"]
        self.assertEqual(settings["max_retry_issues_per_run"], 10)
        self.assertEqual(settings["max_retry_runs"], 3)

    def test_new_issue_cap_defaults_to_twenty(self):
        path = self.write_config("repositories: []\n")
        self.assertEqual(
            score.load_config(path)["scoring"]["max_new_issues_per_run"], 20
        )

    def test_new_issue_cap_is_loaded_and_can_be_unlimited(self):
        path = self.write_config(
            "repositories: []\n"
            "scoring:\n"
            "  max_new_issues_per_run: 0\n"
        )
        self.assertEqual(
            score.load_config(path)["scoring"]["max_new_issues_per_run"], 0
        )

    def test_retry_settings_are_loaded(self):
        path = self.write_config(
            "repositories: []\n"
            "scoring:\n"
            "  max_retry_issues_per_run: 4\n"
            "  max_retry_runs: 0\n"
        )
        settings = score.load_config(path)["scoring"]
        self.assertEqual(settings["max_retry_issues_per_run"], 4)
        self.assertEqual(settings["max_retry_runs"], 0)

    def test_negative_retry_setting_is_rejected(self):
        path = self.write_config(
            "repositories: []\n"
            "scoring:\n"
            "  max_retry_runs: -1\n"
        )
        with self.assertRaisesRegex(ValueError, "max_retry_runs"):
            score.load_config(path)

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


class NewIssueCapTests(unittest.TestCase):
    def make_issues(self, counts):
        issues = []
        for repo, count in counts.items():
            for number in range(1, count + 1):
                issues.append(
                    make_issue(issue_id=f"{repo}#{number}", repo=repo, number=number)
                )
        return issues

    def test_cap_empty_or_unlimited_returns_input(self):
        issues = self.make_issues({"a/one": 3})
        self.assertEqual(score.cap_new_issues(issues, 0), issues)
        self.assertEqual(score.cap_new_issues(issues, 10), issues)

    def test_cap_round_robins_across_repositories(self):
        issues = self.make_issues({"a/one": 4, "b/two": 4, "c/three": 2})
        capped = score.cap_new_issues(issues, 5)
        self.assertEqual(len(capped), 5)
        counts = {}
        for issue in capped:
            counts[issue["repo"]] = counts.get(issue["repo"], 0) + 1
        self.assertEqual(counts, {"a/one": 2, "b/two": 2, "c/three": 1})
        self.assertEqual(len({issue["issue_id"] for issue in capped}), 5)


class ScoringCandidateTests(unittest.TestCase):
    def test_scored_and_exhausted_issues_are_skipped(self):
        issues = [
            make_issue(issue_id="acme/project#1", number=1),
            make_issue(issue_id="acme/project#2", number=2),
            make_issue(issue_id="acme/project#3", number=3),
        ]
        state = [
            {"issue_id": "acme/project#1", "scoring_status": "scored"},
            {"issue_id": "acme/project#2", "scoring_status": "error",
             "scoring_attempts": 3},
        ]
        candidates = score.new_scoring_candidates(issues, state, max_runs=3)
        self.assertEqual([item["issue_id"] for item in candidates],
                         ["acme/project#3"])

    def test_failed_scores_are_prioritized(self):
        issues = [
            make_issue(issue_id="acme/project#1", number=1),
            make_issue(issue_id="acme/project#2", number=2),
        ]
        state = [
            {"issue_id": "acme/project#1", "scoring_status": None},
            {"issue_id": "acme/project#2", "scoring_status": "error",
             "scoring_attempts": 1},
        ]
        candidates = score.new_scoring_candidates(issues, state, max_runs=3)
        self.assertEqual([item["issue_id"] for item in candidates],
                         ["acme/project#2", "acme/project#1"])


class RetryCandidateTests(unittest.TestCase):
    def test_only_open_failed_issues_below_attempt_cap_are_retried(self):
        refreshed = [
            make_issue(issue_id="acme/project#1", number=1),
            make_issue(issue_id="acme/project#2", number=2),
            make_issue(issue_id="acme/project#3", number=3),
            make_issue(issue_id="acme/project#4", number=4, state="closed"),
            make_issue(issue_id="acme/project#5", number=5, body=""),
        ]
        state = [
            {"issue_id": "acme/project#1", "status": "open", "scoring_status": "error",
             "scoring_attempts": 1},
            {"issue_id": "acme/project#2", "status": "open", "scoring_status": "scored"},
            {"issue_id": "acme/project#3", "status": "open", "scoring_status": "error",
             "scoring_attempts": 3},
            {"issue_id": "acme/project#4", "status": "closed", "scoring_status": "error"},
            {"issue_id": "acme/project#5", "status": "open", "scoring_status": None},
        ]
        candidates = score.retry_candidates(
            {"refreshed_existing_issues": refreshed}, state, max_runs=3, limit=10
        )
        self.assertEqual([item["issue_id"] for item in candidates], ["acme/project#1"])

    def test_failed_scores_are_retried_before_never_scored_issues(self):
        refreshed = [
            make_issue(issue_id="acme/project#1", number=1),
            make_issue(issue_id="acme/project#2", number=2),
        ]
        state = [
            {"issue_id": "acme/project#1", "status": "open", "scoring_status": None},
            {"issue_id": "acme/project#2", "status": "open",
             "scoring_status": "error", "scoring_attempts": 1},
        ]
        candidates = score.retry_candidates(
            {"refreshed_existing_issues": refreshed}, state, max_runs=3, limit=1
        )
        self.assertEqual([item["issue_id"] for item in candidates],
                         ["acme/project#2"])

    def test_retry_limit_caps_candidates(self):
        refreshed = [
            make_issue(issue_id=f"acme/project#{index}", number=index)
            for index in range(1, 6)
        ]
        state = [
            {"issue_id": f"acme/project#{index}", "status": "open",
             "scoring_status": "error", "scoring_attempts": 1}
            for index in range(1, 6)
        ]
        candidates = score.retry_candidates(
            {"refreshed_existing_issues": refreshed}, state, max_runs=3, limit=2
        )
        self.assertEqual(len(candidates), 2)


class PreflightTests(unittest.TestCase):
    class StubScorer:
        provider = "stub"
        model = "stub-1"

        def __init__(self):
            self.checked = False

        def check(self):
            self.checked = True

    def preflight(self, repository_count, provider="stub"):
        config = {
            "repository_count": repository_count,
            "scoring": {"options": {}},
        }
        with redirect_stdout(io.StringIO()):
            return score.preflight(config, provider, None)

    def test_empty_watchlist_skips_scoring_checks(self):
        with patch.object(score, "create_scorer") as create:
            self.assertEqual(self.preflight(0), 0)
        create.assert_not_called()

    def test_checker_is_called_when_watchlist_is_configured(self):
        stub = self.StubScorer()
        with patch.object(score, "create_scorer", return_value=stub):
            self.assertEqual(self.preflight(2), 0)
        self.assertTrue(stub.checked)

    def test_configured_watchlist_requires_a_provider(self):
        with self.assertRaisesRegex(ValueError, "scoring is disabled"):
            self.preflight(2, provider=None)


class ProviderCheckTests(unittest.TestCase):
    def make_scorer(self):
        with patch.dict(os.environ, {"CRUMB_SCORER_API_KEY": "test-key"}):
            return OpenAICompatibleScorer(model="test-model")

    def test_check_accepts_reachable_endpoint(self):
        scorer = self.make_scorer()
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"{}"
        with patch(
            "scoring.providers.openai_compatible.urllib.request.urlopen",
            return_value=response,
        ):
            scorer.check()

    def test_check_allows_missing_models_endpoint(self):
        scorer = self.make_scorer()
        error = urllib.error.HTTPError(
            "https://api.test/v1/models", 404, "not found", {}, None
        )
        with patch(
            "scoring.providers.openai_compatible.urllib.request.urlopen",
            side_effect=error,
        ):
            scorer.check()

    def test_check_rejects_rejected_credentials(self):
        scorer = self.make_scorer()
        error = urllib.error.HTTPError(
            "https://api.test/v1/models", 401, "unauthorized", {}, None
        )
        with patch(
            "scoring.providers.openai_compatible.urllib.request.urlopen",
            side_effect=error,
        ), self.assertRaisesRegex(ScoringError, "credentials were rejected"):
            scorer.check()

    def test_check_rejects_unreachable_endpoint(self):
        scorer = self.make_scorer()
        error = urllib.error.URLError("dns lookup failed")
        with patch(
            "scoring.providers.openai_compatible.urllib.request.urlopen",
            side_effect=error,
        ), self.assertRaisesRegex(ScoringError, "unreachable"):
            scorer.check()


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

    def test_pending_issue_is_retried_from_state(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        pending_id = "acme/project#9"
        discovery = root / "discovery.json"
        discovery.write_text(json.dumps({
            "eligible_new_issues": [make_issue()],
            "refreshed_existing_issues": [
                make_issue(issue_id=pending_id, number=9, title="Pending issue")
            ],
        }))
        state = root / "state.json"
        state.write_text(json.dumps({
            "schema_version": 1,
            "issues": [{
                "issue_id": pending_id,
                "repo": "acme/project",
                "number": 9,
                "title": "Pending issue",
                "url": "https://github.com/acme/project/issues/9",
                "status": "open",
                "scoring_status": "error",
                "scoring_attempts": 1,
            }],
        }))
        config = root / "repos.yaml"
        config.write_text("repositories: []\n", encoding="utf-8")
        output = root / "scores.json"

        argv = [
            "score.py", "--provider", "fake",
            "--input", str(discovery), "--output", str(output),
            "--config", str(config), "--existing-state", str(state),
        ]
        with patch.object(sys, "argv", argv), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = score.main()

        self.assertEqual(code, 0)
        results = json.loads(output.read_text())["results"]
        self.assertEqual(
            {record["issue_id"] for record in results},
            {make_issue()["issue_id"], pending_id},
        )
        retried = next(record for record in results if record["issue_id"] == pending_id)
        self.assertEqual(retried["status"], "scored")

    def test_new_issue_cap_limits_scored_results(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        issues = []
        for repo in ("a/one", "b/two", "c/three"):
            for number in range(1, 10):
                issues.append(
                    make_issue(issue_id=f"{repo}#{number}", repo=repo, number=number)
                )
        discovery = root / "discovery.json"
        discovery.write_text(json.dumps({"eligible_new_issues": issues}))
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
        results = json.loads(output.read_text())["results"]
        self.assertEqual(len(results), 20)
        self.assertEqual(len({record["repo"] for record in results}), 3)
        self.assertEqual(len({record["issue_id"] for record in results}), 20)

    def test_new_issue_cap_skips_already_scored_issues(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        issues = [make_issue(issue_id=f"acme/project#{n}", number=n)
                  for n in range(1, 26)]
        scored = {f"acme/project#{n}" for n in range(1, 6)}
        discovery = root / "discovery.json"
        discovery.write_text(json.dumps({"eligible_new_issues": issues}))
        state = root / "state.json"
        state.write_text(json.dumps({"issues": [
            {"issue_id": issue_id, "scoring_status": "scored"}
            for issue_id in scored
        ]}))
        config = root / "repos.yaml"
        config.write_text("repositories: []\n", encoding="utf-8")
        output = root / "scores.json"

        argv = [
            "score.py", "--provider", "fake",
            "--input", str(discovery), "--output", str(output),
            "--config", str(config), "--existing-state", str(state),
        ]
        with patch.object(sys, "argv", argv), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = score.main()

        self.assertEqual(code, 0)
        results = json.loads(output.read_text())["results"]
        self.assertEqual(len(results), 20)
        self.assertFalse(scored & {record["issue_id"] for record in results})

    def test_check_fails_fast_without_api_key(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = Path(directory.name) / "repos.yaml"
        config.write_text(
            "repositories:\n"
            "  - acme/project\n"
            "scoring:\n"
            "  enabled: true\n"
            "  provider: openai_compatible\n"
            "  options:\n"
            "    model: gpt-4.1-mini\n",
            encoding="utf-8",
        )
        stderr = io.StringIO()
        argv = [
            "score.py", "--check",
            "--config", str(config), "--provider", "openai_compatible",
        ]
        with patch.dict(os.environ, {"CRUMB_SCORER_API_KEY": ""}), \
             patch.object(sys, "argv", argv), \
             redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = score.main()

        self.assertEqual(code, 1)
        self.assertIn("CRUMB_SCORER_API_KEY", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
