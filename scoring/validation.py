"""Validate model scoring drafts and turn them into trusted results."""
from __future__ import annotations

from typing import Any

from scoring.base import (
    DIMENSIONS,
    EFFORT_TIERS,
    MIN_BACKEND_FIT,
    MIN_TOTAL_SCORE,
    WEIGHTS,
    DimensionScore,
    ScoreResult,
    ScoringError,
)

MAX_RATIONALE_CHARS = 600
MAX_EVIDENCE_CHARS = 400
MAX_EVIDENCE_ITEMS = 5
MAX_WHY_CRUMB_CHARS = 600
MAX_GPU_NOTES_CHARS = 400
MAX_RED_FLAG_CHARS = 300
MAX_RED_FLAGS = 10


def _normalize(text: str) -> str:
    return " ".join(text.lower().split())


def _text(value: Any, label: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise ScoringError(f"{label} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ScoringError(f"{label} must not be empty")
    if len(cleaned) > max_chars:
        raise ScoringError(f"{label} exceeds {max_chars} characters")
    return cleaned


def _issue_text(issue: dict[str, Any]) -> str:
    parts = [str(issue.get("title") or ""), str(issue.get("body") or "")]
    parts.extend(str(label) for label in issue.get("labels") or [])
    return _normalize("\n".join(parts))


def _dimension(
    draft: dict[str, Any], name: str, issue_text: str
) -> DimensionScore:
    entry = draft.get(name)
    if not isinstance(entry, dict):
        raise ScoringError(f"'{name}' must be an object")

    score = entry.get("score")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 10:
        raise ScoringError(f"'{name}.score' must be an integer from 0 to 10")

    rationale = _text(entry.get("rationale"), f"{name}.rationale", MAX_RATIONALE_CHARS)

    raw_evidence = entry.get("evidence")
    if not isinstance(raw_evidence, list) or not raw_evidence:
        raise ScoringError(f"'{name}.evidence' must be a non-empty list")
    evidence = []
    for item in raw_evidence[:MAX_EVIDENCE_ITEMS]:
        quote = _text(item, f"{name}.evidence", MAX_EVIDENCE_CHARS)
        if _normalize(quote) not in issue_text:
            raise ScoringError(
                f"{name}.evidence quote not found in the issue text: {quote[:80]!r}"
            )
        evidence.append(quote)

    return DimensionScore(score=score, rationale=rationale, evidence=tuple(evidence))


def _red_flags(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ScoringError("'red_flags' must be a list of strings")
    return tuple(
        _text(item, "red_flags", MAX_RED_FLAG_CHARS)
        for item in value[:MAX_RED_FLAGS]
    )


def build_score_result(
    issue: dict[str, Any],
    draft: dict[str, Any],
    *,
    provider: str,
    model: str,
    rubric_version: int,
    scored_at: str,
    fingerprint: str,
) -> ScoreResult:
    """Validate one draft against the rubric and compute the weighted total."""
    if not isinstance(draft, dict):
        raise ScoringError("scoring draft must be a JSON object")

    issue_id = _text(issue.get("issue_id"), "issue_id", 200)
    repo = _text(issue.get("repo"), "repo", 200)
    try:
        number = int(issue.get("number"))
    except (TypeError, ValueError) as exc:
        raise ScoringError(f"issue number must be an integer: {exc}") from exc

    issue_text = _issue_text(issue)
    dimensions = {
        name: _dimension(draft, name, issue_text) for name in DIMENSIONS
    }

    effort = draft.get("effort")
    if effort not in EFFORT_TIERS:
        raise ScoringError(
            f"'effort' must be one of {', '.join(EFFORT_TIERS)}"
        )

    needs_gpu = draft.get("needs_gpu", False)
    if not isinstance(needs_gpu, bool):
        raise ScoringError("'needs_gpu' must be a boolean")

    gpu_notes_raw = draft.get("gpu_notes")
    if gpu_notes_raw is None:
        gpu_notes = ""
    else:
        gpu_notes = _text(gpu_notes_raw, "gpu_notes", MAX_GPU_NOTES_CHARS) \
            if str(gpu_notes_raw).strip() else ""

    total = round(
        sum(WEIGHTS[name] * dimensions[name].score for name in DIMENSIONS), 1
    )
    surfaced = total >= MIN_TOTAL_SCORE \
        and dimensions["backend_fit"].score >= MIN_BACKEND_FIT

    return ScoreResult(
        issue_id=issue_id,
        repo=repo,
        number=number,
        title=str(issue.get("title") or ""),
        url=str(issue.get("url") or ""),
        backend_fit=dimensions["backend_fit"],
        actionability=dimensions["actionability"],
        war_dogs=dimensions["war_dogs"],
        mergeability=dimensions["mergeability"],
        total=total,
        surfaced=surfaced,
        effort=effort,
        why_crumb=_text(draft.get("why_crumb"), "why_crumb", MAX_WHY_CRUMB_CHARS),
        needs_gpu=needs_gpu,
        gpu_notes=gpu_notes,
        red_flags=_red_flags(draft.get("red_flags")),
        provider=provider,
        model=model,
        rubric_version=rubric_version,
        scored_at=scored_at,
        fingerprint=fingerprint,
    )
