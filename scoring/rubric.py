"""Scoring rubric, prompt construction and output schema."""
from __future__ import annotations

import json
from typing import Any

from scoring.base import EFFORT_TIERS

RUBRIC_VERSION = 1

DEFAULT_MAX_BODY_CHARS = 6000

SYSTEM_PROMPT = """You are CrumbRadar's scoring engine. You evaluate ONE GitHub issue at a \
time and decide whether it is an overlooked, high-impact backend/systems issue worth \
contributing to. Be strict and evidence-driven.

Score each dimension independently from 0 to 10.

1. backend_fit (weight 35%)
   Is this genuinely backend/systems work: runtime behaviour, concurrency, lifecycle,
   networking, storage, caching, scheduling, performance, integration plumbing?
   Low scores for docs, UI, product features, or purely cosmetic requests.

2. actionability (weight 25%)
   Can a contributor reproduce and fix it? Look for concrete symptoms, logs, stack
   traces, versions, environment, and a clear expected behaviour. Missing reproduction
   information must lower this score.

3. war_dogs (weight 20%)
   Measures why this problem is overlooked and worth hunting.
   HIGH (9-10): a bug in a neglected secondary backend or integration; an intermittent
   concurrency or lifecycle failure; an operational issue users hit under load; a
   confirmed bug that stayed unresolved despite being reported; a non-flashy issue
   with meaningful production impact.
   LOW (0-4): a flagship feature under active development; a highly visible P0 outage
   likely to get immediate maintainer attention; a feature request with no demonstrated
   operational pain; a popular roadmap item rather than an overlooked defect.

4. mergeability (weight 20%)
   Is a contained, reviewable fix plausible? Consider scope, blast radius, API
   stability, test surface, and whether ownership is clear. Prefer small localized
   fixes over architectural rewrites.

Classify effort:
- "warm-up": localized fix, clear reproduction, limited code surface, laptop-testable.
- "systems": concurrency, lifecycle, networking or deeper backend behaviour, requiring
  investigation and meaningful tests.
- "skip": excessive scope, unclear ownership or reproduction, breaking architectural
  change, or impractical infrastructure requirements.

GPU requirements are an independent flag (needs_gpu), not an effort tier. A
GPU-dependent issue is not automatically "skip".

Rules:
- Every dimension's evidence MUST be verbatim short quotes copied from the issue
  title, body, or labels. Never invent or paraphrase quotes.
- Copy exact, contiguous text. Do not add punctuation, use ellipses (...), or join
  separate passages. If you shorten a quote, cut it at a clean word boundary.
- Quote one passage at a time. Do not join list items, skip code-fence lines, or
  splice separate sentences together.
- If the issue lacks information, say so in the rationale and lower the affected score.
- Do not reward popularity, novelty, or difficulty.
- Respond with exactly one JSON object and nothing else.

Output schema:
{
  "backend_fit":   {"score": 0-10, "rationale": "<= 400 chars", "evidence": ["verbatim quote"]},
  "actionability": {"score": 0-10, "rationale": "<= 400 chars", "evidence": ["verbatim quote"]},
  "war_dogs":      {"score": 0-10, "rationale": "<= 400 chars", "evidence": ["verbatim quote"]},
  "mergeability":  {"score": 0-10, "rationale": "<= 400 chars", "evidence": ["verbatim quote"]},
  "effort": "warm-up" | "systems" | "skip",
  "why_crumb": "one or two sentences on why this is an overlooked crumb",
  "needs_gpu": true | false,
  "gpu_notes": "required GPU/hardware context, or an empty string",
  "red_flags": ["short warning, if any"]
}
"""


def truncate_body(body: str, max_chars: int = DEFAULT_MAX_BODY_CHARS) -> str:
    if max_chars <= 0 or len(body) <= max_chars:
        return body
    return body[:max_chars].rstrip() + "\n...[truncated]"


def build_user_prompt(
    issue: dict[str, Any], max_body_chars: int = DEFAULT_MAX_BODY_CHARS
) -> str:
    payload = {
        "repository": issue.get("repo"),
        "repository_description": issue.get("repo_description") or "",
        "issue_number": issue.get("number"),
        "title": issue.get("title"),
        "body": truncate_body(str(issue.get("body") or ""), max_body_chars),
        "labels": list(issue.get("labels") or []),
        "signals": issue.get("signals") or {},
        "comment_count": issue.get("comment_count"),
        "linked_pull_requests": [
            {
                "number": pr.get("number"),
                "state": pr.get("state"),
                "merged": pr.get("merged"),
                "will_close_target": pr.get("will_close_target"),
            }
            for pr in issue.get("linked_prs") or []
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


__all__ = [
    "DEFAULT_MAX_BODY_CHARS",
    "EFFORT_TIERS",
    "RUBRIC_VERSION",
    "SYSTEM_PROMPT",
    "build_user_prompt",
    "truncate_body",
]
