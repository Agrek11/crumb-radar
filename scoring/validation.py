"""Validate model scoring drafts and turn them into trusted results."""
from __future__ import annotations

import re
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


_ELLIPSIS = re.compile(r"\s*(?:\.{3,}|…)\s*")
_EDGE_PUNCTUATION = " \t\r\n.,;:!?…\"'`()[]{}<>"
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MARKDOWN_FENCE = re.compile(r"^[ \t]*```[^\n]*(?:\n|$)", re.MULTILINE)
_MARKDOWN_LIST_NUMBER = re.compile(r"^[ \t]*\d+[.)][ \t]+", re.MULTILINE)
_INLINE_NUMBER = re.compile(r"\d+\.[ \t]+")
_MARKDOWN_PARENTHETICAL = re.compile(r"\([^()\n]*\)")
_HTML_TAG = re.compile(
    r"</?(?:details|summary|code|pre|br|p|a|b|i|em|strong|ul|ol|li|img|div|"
    r"span|table|thead|tbody|tr|td|th|blockquote|h[1-6])(?:\s[^>]*)?>",
    re.IGNORECASE,
)
_SEARCH_SKIP = frozenset("*`|~:;,._->[]()\\")


def _visible_with_positions(
    text: str, strip_asides: bool = False
) -> tuple[str, list[int]]:
    """Drop markdown scaffolding while keeping original character offsets."""
    visible: list[str] = []
    positions: list[int] = []
    index = 0
    while index < len(text):
        fence = _MARKDOWN_FENCE.match(text, index)
        if fence:
            index = fence.end()
            continue
        marker = _MARKDOWN_LIST_NUMBER.match(text, index)
        if marker:
            index = marker.end()
            continue
        marker = _INLINE_NUMBER.match(text, index)
        if marker:
            index = marker.end()
            continue
        tag = _HTML_TAG.match(text, index)
        if tag:
            index = tag.end()
            continue
        link = _MARKDOWN_LINK.match(text, index)
        if link:
            for offset in range(link.start(1), link.end(1)):
                visible.append(text[offset])
                positions.append(offset)
            index = link.end()
            continue
        if strip_asides:
            aside = _MARKDOWN_PARENTHETICAL.match(text, index)
            if aside:
                index = aside.end()
                continue
        visible.append(text[index])
        positions.append(index)
        index += 1
    return "".join(visible), positions


def _searchable(text: str, strip_asides: bool = False) -> str:
    """Canonical form that ignores case, whitespace, markdown and punctuation."""
    visible, _ = _visible_with_positions(text, strip_asides)
    chars: list[str] = []
    pending_space = False
    for char in visible:
        if char.isspace():
            pending_space = bool(chars)
            continue
        if char in _SEARCH_SKIP:
            continue
        if pending_space:
            chars.append(" ")
            pending_space = False
        chars.append(char.lower())
    return "".join(chars)


def _normalized_with_positions(
    text: str, strip_asides: bool = False
) -> tuple[str, list[int]]:
    """Canonicalize text while tracking original character offsets."""
    visible, visible_positions = _visible_with_positions(text, strip_asides)
    chars: list[str] = []
    positions: list[int] = []
    pending_space = None
    for index, char in enumerate(visible):
        if char.isspace():
            if chars and pending_space is None:
                pending_space = visible_positions[index]
            continue
        if char in _SEARCH_SKIP:
            continue
        if pending_space is not None:
            chars.append(" ")
            positions.append(pending_space)
            pending_space = None
        chars.append(char.lower())
        positions.append(visible_positions[index])
    return "".join(chars), positions


def _source_quote(source: str, quote: str) -> str | None:
    """Return the exact source slice for a model quote, repairing safe defects.

    Models commonly add terminal punctuation, elide text with an ellipsis, drop
    markdown, or join passages. Accept those cases only by returning text that
    really occurs in the issue.
    """
    contexts = [
        (*_normalized_with_positions(source, False), False),
        (*_normalized_with_positions(source, True), True),
    ]

    def locate(candidate: str) -> str | None:
        for normalized, positions, strip_asides in contexts:
            needle = _searchable(candidate, strip_asides).strip(_EDGE_PUNCTUATION)
            if not needle:
                continue
            start = normalized.find(needle)
            if start < 0:
                continue
            end = start + len(needle) - 1
            return source[positions[start]:positions[end] + 1]
        return None

    exact = locate(quote)
    if exact is not None:
        return exact

    fragments = [part for part in _ELLIPSIS.split(quote) if part.strip()]
    repaired = [locate(part) for part in fragments]
    repaired = [
        part for part in repaired
        if part is not None and len(_normalize(part)) >= 12
    ]
    if repaired:
        return max(repaired, key=lambda part: len(_normalize(part)))

    words = _searchable(quote).split()
    for end in range(len(words) - 1, 0, -1):
        prefix = " ".join(words[:end])
        if len(prefix) < 24:
            break
        found = locate(prefix)
        if found is not None:
            return found
    return None


def _text(value: Any, label: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise ScoringError(f"{label} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ScoringError(f"{label} must not be empty")
    if len(cleaned) > max_chars:
        raise ScoringError(f"{label} exceeds {max_chars} characters")
    return cleaned


def _evidence_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ScoringError(f"{label} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ScoringError(f"{label} must not be empty")
    return cleaned[:MAX_EVIDENCE_CHARS].rstrip()


def _issue_source(issue: dict[str, Any]) -> str:
    parts = [str(issue.get("title") or ""), str(issue.get("body") or "")]
    parts.extend(str(label) for label in issue.get("labels") or [])
    return "\n".join(parts)


def _dimension(
    draft: dict[str, Any], name: str, issue_source: str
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
        quote = _evidence_text(item, f"{name}.evidence")
        resolved = _source_quote(issue_source, quote)
        if resolved is None:
            raise ScoringError(
                f"{name}.evidence quote not found in the issue text: {quote[:80]!r}"
            )
        evidence.append(resolved)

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

    issue_source = _issue_source(issue)
    dimensions = {
        name: _dimension(draft, name, issue_source) for name in DIMENSIONS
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
