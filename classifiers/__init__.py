"""Classifier adapters and provider registry."""
from __future__ import annotations

from typing import Any, Callable

from classifiers.base import ClassificationResult, OneShotClassifier

_CLASSIFIER_FACTORIES: dict[str, Callable[..., OneShotClassifier]] = {}


def register_classifier(
    name: str, factory: Callable[..., OneShotClassifier]
) -> None:
    """Register a provider adapter under a configuration name."""
    if not name or name in _CLASSIFIER_FACTORIES:
        raise ValueError(f"Classifier provider already registered or invalid: {name!r}")
    _CLASSIFIER_FACTORIES[name] = factory


def create_classifier(provider: str, options: dict[str, Any] | None = None) -> OneShotClassifier:
    """Create a configured classifier without coupling the scanner to its SDK."""
    try:
        factory = _CLASSIFIER_FACTORIES[provider]
    except KeyError as exc:
        available = ", ".join(sorted(_CLASSIFIER_FACTORIES)) or "none"
        raise ValueError(
            f"Unknown classifier provider {provider!r}; registered providers: {available}"
        ) from exc
    return factory(**(options or {}))


def _create_typesafe_jev(**options: Any) -> OneShotClassifier:
    # Keep provider-specific SDK imports lazy so disabled adapters add no runtime
    # coupling to the scanner. A new provider follows this same factory pattern.
    try:
        from classifiers.typesafe_jev import TypeSafeJevClassifier
    except ImportError as exc:
        raise ValueError(
            "The 'typesafe_jev' classifier requires its optional provider SDK; "
            "install it with 'pip install -r requirements-classifier.txt' "
            f"({exc})"
        ) from exc

    return TypeSafeJevClassifier(**options)


register_classifier("typesafe_jev", _create_typesafe_jev)

__all__ = [
    "ClassificationResult",
    "OneShotClassifier",
    "create_classifier",
    "register_classifier",
]
