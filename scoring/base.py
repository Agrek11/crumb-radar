"""Provider-neutral contract for CrumbRadar issue scoring."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

STATUS_SCORED = "scored"
STATUS_ERROR = "error"

DIMENSIONS = ("backend_fit", "actionability", "war_dogs", "mergeability")

WEIGHTS = {
    "backend_fit": 3.5,
    "actionability": 2.5,
    "war_dogs": 2.0,
    "mergeability": 2.0,
}

EFFORT_TIERS = ("warm-up", "systems", "skip")

MIN_TOTAL_SCORE = 75.0
MIN_BACKEND_FIT = 6

_SCORED_FIELDS = (
    "issue_id", "repo", "number", "title", "url",
    "total", "surfaced", "effort", "why_crumb",
    "needs_gpu", "gpu_notes", "red_flags",
    "provider", "model", "rubric_version", "scored_at", "fingerprint", "status",
)


class ScoringError(RuntimeError):
    """Raised when a scorer response cannot be trusted as a valid score."""


@dataclass(frozen=True)
class DimensionScore:
    score: int
    rationale: str
    evidence: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class ScoreResult:
    issue_id: str
    repo: str
    number: int
    title: str
    url: str
    backend_fit: DimensionScore
    actionability: DimensionScore
    war_dogs: DimensionScore
    mergeability: DimensionScore
    total: float
    surfaced: bool
    effort: str
    why_crumb: str
    needs_gpu: bool
    gpu_notes: str
    red_flags: tuple[str, ...]
    provider: str
    model: str
    rubric_version: int
    scored_at: str
    fingerprint: str
    status: str = STATUS_SCORED

    def to_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "issue_id": self.issue_id,
            "repo": self.repo,
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "scores": {
                "backend_fit": self.backend_fit.to_dict(),
                "actionability": self.actionability.to_dict(),
                "war_dogs": self.war_dogs.to_dict(),
                "mergeability": self.mergeability.to_dict(),
            },
            "total": self.total,
            "surfaced": self.surfaced,
            "effort": self.effort,
            "why_crumb": self.why_crumb,
            "needs_gpu": self.needs_gpu,
            "gpu_notes": self.gpu_notes,
            "red_flags": list(self.red_flags),
            "provider": self.provider,
            "model": self.model,
            "rubric_version": self.rubric_version,
            "scored_at": self.scored_at,
            "fingerprint": self.fingerprint,
            "status": self.status,
        }
        return record


class IssueScorer(Protocol):
    """A provider adapter that returns a raw scoring draft for validation."""

    provider: str
    model: str

    def score(self, issue: dict[str, Any]) -> dict[str, Any]:
        """Return one raw JSON-object draft; validation lives in the pipeline."""
        ...


_FENCE = re.compile(r"^```[A-Za-z0-9_-]*\s*|\s*```$", re.MULTILINE)


def extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object, tolerating markdown fences and surrounding prose."""
    if not isinstance(text, str) or not text.strip():
        raise ScoringError("scorer returned an empty response")
    candidate = _FENCE.sub("", text.strip()).strip()
    try:
        parsed = json.loads(candidate)
    except ValueError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise ScoringError("scorer response did not contain a JSON object")
        try:
            parsed = json.loads(candidate[start:end + 1])
        except ValueError as exc:
            raise ScoringError(f"scorer response was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ScoringError("scorer response JSON must be an object")
    return parsed


def issue_fingerprint(
    issue: dict[str, Any], provider: str, model: str, rubric_version: int
) -> str:
    """Identify an exact scoring input so unchanged issues are not rescored."""
    content = "\n".join([
        str(issue.get("title") or ""),
        str(issue.get("body") or ""),
        " ".join(sorted(str(label) for label in issue.get("labels") or [])),
    ])
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    key = f"{rubric_version}|{provider}|{model}|{issue.get('issue_id')}|{content_hash}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()
