"""Deterministic scorer for tests and local runs without a provider."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from scoring.base import DIMENSIONS

_QUOTE_LIMIT = 120


def _default_draft() -> dict[str, Any]:
    return {
        "backend_fit": {
            "score": 8, "rationale": "Backend runtime behaviour.", "evidence": [],
        },
        "actionability": {
            "score": 8, "rationale": "Reproduction details available.", "evidence": [],
        },
        "war_dogs": {
            "score": 8, "rationale": "Neglected operational defect.", "evidence": [],
        },
        "mergeability": {
            "score": 8, "rationale": "Contained fix with a plausible test.", "evidence": [],
        },
        "effort": "systems",
        "why_crumb": "Deterministic fake scorer used for tests and dry runs.",
        "needs_gpu": False,
        "gpu_notes": "",
        "red_flags": [],
    }


class FakeIssueScorer:
    """Valid-by-construction scorer; no network calls."""

    provider = "fake"

    def __init__(self, model: str = "fake-1", draft: dict[str, Any] | None = None) -> None:
        self.model = model
        self._draft = deepcopy(draft) if draft is not None else _default_draft()

    def score(self, issue: dict[str, Any]) -> dict[str, Any]:
        draft = deepcopy(self._draft)
        quote = str(issue.get("title") or issue.get("body") or "issue")[:_QUOTE_LIMIT]
        for name in DIMENSIONS:
            dimension = draft.get(name)
            if isinstance(dimension, dict):
                dimension["evidence"] = [quote]
        return draft
