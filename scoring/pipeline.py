"""Turn validated scorer output into scores.json records, with fail-open errors."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from scoring.base import (
    STATUS_ERROR,
    STATUS_SCORED,
    IssueScorer,
    ScoringError,
    issue_fingerprint,
)
from scoring.rubric import RUBRIC_VERSION
from scoring.validation import build_score_result

MAX_ATTEMPTS = 2


def _error_record(
    issue: dict[str, Any],
    *,
    error: Exception,
    provider: str,
    model: str,
    rubric_version: int,
    scored_at: str,
    fingerprint: str,
    attempts: int,
) -> dict[str, Any]:
    return {
        "issue_id": issue.get("issue_id"),
        "repo": issue.get("repo"),
        "number": issue.get("number"),
        "title": issue.get("title"),
        "url": issue.get("url"),
        "scores": None,
        "total": None,
        "surfaced": False,
        "effort": None,
        "why_crumb": None,
        "needs_gpu": None,
        "gpu_notes": None,
        "red_flags": [],
        "provider": provider,
        "model": model,
        "rubric_version": rubric_version,
        "scored_at": scored_at,
        "fingerprint": fingerprint,
        "status": STATUS_ERROR,
        "error": str(error),
        "attempts": attempts,
    }


def score_issues(
    issues: Iterable[dict[str, Any]],
    scorer: IssueScorer,
    *,
    existing: Iterable[dict[str, Any]] | None = None,
    repo_descriptions: dict[str, str] | None = None,
    rubric_version: int = RUBRIC_VERSION,
    max_attempts: int = MAX_ATTEMPTS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Score issues, reusing cached records and failing open on scorer errors."""
    moment = now or datetime.now(timezone.utc)
    scored_at = moment.isoformat()
    descriptions = repo_descriptions or {}

    cached: dict[str, dict[str, Any]] = {}
    for record in existing or []:
        if isinstance(record, dict) and record.get("issue_id"):
            cached[str(record["issue_id"])] = record

    results: list[dict[str, Any]] = []
    for issue in issues:
        issue_id = str(issue.get("issue_id"))
        fingerprint = issue_fingerprint(
            issue, scorer.provider, scorer.model, rubric_version
        )
        previous = cached.get(issue_id)
        if (
            previous is not None
            and previous.get("fingerprint") == fingerprint
            and previous.get("status") == STATUS_SCORED
        ):
            results.append(previous)
            continue

        prompt_issue = dict(issue)
        prompt_issue["repo_description"] = descriptions.get(str(issue.get("repo")), "")

        last_error: Exception = ScoringError("scorer produced no result")
        for attempt in range(1, max_attempts + 1):
            try:
                draft = scorer.score(prompt_issue)
                result = build_score_result(
                    issue,
                    draft,
                    provider=scorer.provider,
                    model=scorer.model,
                    rubric_version=rubric_version,
                    scored_at=scored_at,
                    fingerprint=fingerprint,
                )
            except ScoringError as exc:
                last_error = exc
                continue
            results.append(result.to_dict())
            break
        else:
            results.append(_error_record(
                issue,
                error=last_error,
                provider=scorer.provider,
                model=scorer.model,
                rubric_version=rubric_version,
                scored_at=scored_at,
                fingerprint=fingerprint,
                attempts=max_attempts,
            ))
    return results
