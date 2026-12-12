"""TypeSafe Jev implementation of the one-shot classifier contract."""
from __future__ import annotations

import os
from typing import Any

from typesafe_sdk import Choice, TypeSafeClient

from classifiers.base import ClassificationResult


class TypeSafeJevClassifier:
    provider = "typesafe_jev"

    def __init__(self, model: str = "jev-latest") -> None:
        if not os.environ.get("TYPESAFE_API_KEY"):
            raise ValueError("TYPESAFE_API_KEY is required when Jev classification is enabled")
        self.model = model

    def classify(self, issue: dict[str, Any]) -> ClassificationResult:
        state = {
            "repository": issue.get("repo"),
            "title": issue.get("title"),
            "body": issue.get("body"),
            "labels": issue.get("labels", []),
        }
        with TypeSafeClient() as client:
            response = client.system_one(
                state=state,
                model=self.model,
                questions={
                    "triage": Choice(
                        instructions=(
                            "Classify this GitHub issue for a curated engineering issue radar. "
                            "Choose noise only for clearly irrelevant content, spam, abuse, "
                            "or content that is not an engineering issue. Choose relevant for "
                            "bugs, operational problems, technical questions with a concrete "
                            "engineering context, and feature requests related to the project. "
                            "Choose uncertain when evidence is insufficient. Do not judge "
                            "difficulty, importance, novelty, or mergeability."
                        ),
                        criteria={
                            "relevant": "A genuine engineering issue or technical report.",
                            "noise": "Clearly spam, abuse, or unrelated/non-engineering content.",
                            "uncertain": "Not enough evidence to decide safely.",
                        },
                    )
                },
            )
        answer = response.choices["triage"]
        return ClassificationResult(
            label=str(answer.choice),
            confidence=float(answer.confidence) if answer.confidence is not None else None,
            provider=self.provider,
            model=getattr(response, "model", self.model),
        )
