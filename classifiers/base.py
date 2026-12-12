"""Shared contract for one-shot issue classifiers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class ClassificationResult:
    """Provider-neutral classification result."""

    label: str
    confidence: float | None
    provider: str
    model: str | None = None
    details: dict[str, Any] | None = None


class OneShotClassifier(Protocol):
    """A single-call classifier that annotates one issue at a time."""

    provider: str

    def classify(self, issue: dict[str, Any]) -> ClassificationResult:
        """Return an advisory classification for an issue."""
        ...
