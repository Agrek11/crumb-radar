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


def _register_builtins() -> None:
    from classifiers.typesafe_jev import TypeSafeJevClassifier

    register_classifier("typesafe_jev", TypeSafeJevClassifier)


_register_builtins()

__all__ = [
    "ClassificationResult",
    "OneShotClassifier",
    "create_classifier",
    "register_classifier",
]
