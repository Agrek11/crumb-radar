"""Scorer adapters and provider registry."""
from __future__ import annotations

from typing import Any, Callable

from scoring.base import IssueScorer, ScoreResult, ScoringError

_SCORER_FACTORIES: dict[str, Callable[..., IssueScorer]] = {}


def register_scorer(name: str, factory: Callable[..., IssueScorer]) -> None:
    """Register a scoring provider under a configuration name."""
    if not name or name in _SCORER_FACTORIES:
        raise ValueError(f"Scorer provider already registered or invalid: {name!r}")
    _SCORER_FACTORIES[name] = factory


def create_scorer(
    provider: str, options: dict[str, Any] | None = None
) -> IssueScorer:
    """Create a configured scorer without coupling the pipeline to its transport."""
    try:
        factory = _SCORER_FACTORIES[provider]
    except KeyError as exc:
        available = ", ".join(sorted(_SCORER_FACTORIES)) or "none"
        raise ValueError(
            f"Unknown scorer provider {provider!r}; registered providers: {available}"
        ) from exc
    return factory(**(options or {}))


def _create_fake(**options: Any) -> IssueScorer:
    from scoring.fake import FakeIssueScorer

    return FakeIssueScorer(**options)


def _create_openai_compatible(**options: Any) -> IssueScorer:
    try:
        from scoring.providers.openai_compatible import OpenAICompatibleScorer
    except ImportError as exc:
        raise ValueError(
            "The 'openai_compatible' scorer could not be imported; "
            f"check the installation ({exc})"
        ) from exc
    return OpenAICompatibleScorer(**options)


register_scorer("fake", _create_fake)
register_scorer("openai_compatible", _create_openai_compatible)

__all__ = [
    "IssueScorer",
    "ScoreResult",
    "ScoringError",
    "create_scorer",
    "register_scorer",
]
