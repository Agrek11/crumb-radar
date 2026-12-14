#!/usr/bin/env python3
"""Score eligible CrumbRadar issues with a provider-neutral scorer."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from scoring import ScoringError, create_scorer
from scoring.pipeline import score_issues
from scoring.rubric import RUBRIC_VERSION

SCORING_OPTION_KEYS = (
    "model", "base_url", "timeout_seconds", "max_body_chars", "api_key_env", "json_mode",
)

STATE_SCORE_FIELDS = (
    "issue_id", "repo", "number", "title", "url", "scores", "total", "surfaced",
    "effort", "why_crumb", "needs_gpu", "gpu_notes", "red_flags", "provider",
    "model", "rubric_version", "fingerprint",
)


def load_config(path: Path) -> dict[str, Any]:
    """Read scoring settings and optional per-repository descriptions."""
    if not path.is_file():
        raise ValueError(f"Repository configuration not found: {path}")
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(config, dict):
        raise ValueError("config/repos.yaml must contain a mapping")

    settings = config.get("scoring") or {}
    if not isinstance(settings, dict):
        raise ValueError("'scoring' configuration must be a mapping")
    raw_options = settings.get("options") or {}
    if not isinstance(raw_options, dict):
        raise ValueError("scoring.options must be a mapping")
    options = {key: raw_options[key] for key in SCORING_OPTION_KEYS if key in raw_options}
    scoring: dict[str, Any] = {
        "enabled": bool(settings.get("enabled", False)),
        "provider": settings.get("provider"),
        "options": options,
        "max_new_issues_per_run": _non_negative_int(
            settings.get("max_new_issues_per_run"),
            "scoring.max_new_issues_per_run",
            default=20,
        ),
        "max_retry_issues_per_run": _non_negative_int(
            settings.get("max_retry_issues_per_run"),
            "scoring.max_retry_issues_per_run",
            default=10,
        ),
        "max_retry_runs": _non_negative_int(
            settings.get("max_retry_runs"), "scoring.max_retry_runs", default=3
        ),
    }
    if scoring["enabled"] and (
        not isinstance(scoring["provider"], str) or not scoring["provider"]
    ):
        raise ValueError("Enabled scoring requires a provider name")

    descriptions: dict[str, str] = {}
    repositories = config.get("repositories") or []
    if not isinstance(repositories, list):
        raise ValueError("config/repos.yaml must contain a 'repositories' list")
    for entry in repositories:
        if not isinstance(entry, dict):
            continue
        name, description = entry.get("repo"), entry.get("description")
        if isinstance(name, str) and isinstance(description, str) and description.strip():
            descriptions[name] = description.strip()
    return {
        "scoring": scoring,
        "descriptions": descriptions,
        "repository_count": len(repositories),
    }


def _non_negative_int(value: Any, name: str, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def load_existing_scores(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    loaded = json.loads(path.read_text(encoding="utf-8"))
    results = loaded.get("results") if isinstance(loaded, dict) else loaded
    if not isinstance(results, list):
        raise ValueError("Existing scores file must contain a 'results' list")
    return results


def load_state_records(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    loaded = json.loads(path.read_text(encoding="utf-8"))
    issues = loaded.get("issues") if isinstance(loaded, dict) else loaded
    if not isinstance(issues, list):
        raise ValueError("State file must contain an 'issues' list")
    return [item for item in issues if isinstance(item, dict) and item.get("issue_id")]


def load_state_scores(path: Path | None) -> list[dict[str, Any]]:
    """Reuse previously scored issues from the persisted state file."""
    records = []
    for item in load_state_records(path):
        if item.get("scoring_status") != "scored":
            continue
        if not isinstance(item.get("scores"), dict):
            continue
        record = {key: item.get(key) for key in STATE_SCORE_FIELDS}
        record["scored_at"] = item.get("last_scored_at")
        record["status"] = "scored"
        records.append(record)
    return records


def _needs_scoring(record: dict[str, Any] | None, max_runs: int) -> bool:
    """A missing record, unscored issue, or error below the attempt cap needs work."""
    if record is None:
        return True
    status = record.get("scoring_status")
    if status == "scored":
        return False
    if status == "error":
        return max_runs > 0 and int(record.get("scoring_attempts") or 0) < max_runs
    return True


def new_scoring_candidates(
    issues: list[dict[str, Any]],
    state_records: list[dict[str, Any]],
    *,
    max_runs: int,
) -> list[dict[str, Any]]:
    """Eligible issues that still need a score, with failed scores first."""
    known = {str(item["issue_id"]): item for item in state_records}
    candidates = [
        issue for issue in issues
        if isinstance(issue, dict)
        and issue.get("issue_id")
        and _needs_scoring(known.get(str(issue["issue_id"])), max_runs)
    ]
    candidates.sort(
        key=lambda item: known.get(str(item["issue_id"]), {}).get("scoring_status")
        != "error"
    )
    return candidates


def retry_candidates(
    discovery: dict[str, Any],
    state_records: list[dict[str, Any]],
    *,
    max_runs: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Existing open issues whose prior scoring failed, with fresh issue bodies."""
    if max_runs <= 0 or limit <= 0:
        return []
    known = {str(item["issue_id"]): item for item in state_records}
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for issue in discovery.get("refreshed_existing_issues") or []:
        if not isinstance(issue, dict) or not issue.get("issue_id"):
            continue
        issue_id = str(issue["issue_id"])
        record = known.get(issue_id)
        if record is None or issue_id in seen:
            continue
        if not _needs_scoring(record, max_runs):
            continue
        if str(issue.get("state") or "open").lower() != "open":
            continue
        if issue.get("lifecycle_exclusion_reasons"):
            continue
        if not isinstance(issue.get("body"), str) or not issue["body"].strip():
            continue
        candidates.append(issue)
        seen.add(issue_id)
    candidates.sort(
        key=lambda item: (
            known[item["issue_id"]].get("scoring_status") != "error",
            str(item["issue_id"]),
        )
    )
    return candidates[:limit]


def cap_new_issues(
    issues: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    """Cap new scoring fairly across repositories so one repo cannot dominate."""
    if limit <= 0 or len(issues) <= limit:
        return issues
    buckets: dict[str, list[dict[str, Any]]] = {}
    for issue in issues:
        if isinstance(issue, dict):
            buckets.setdefault(str(issue.get("repo")), []).append(issue)
    selected: list[dict[str, Any]] = []
    while len(selected) < limit:
        progressed = False
        for bucket in buckets.values():
            if not bucket:
                continue
            selected.append(bucket.pop(0))
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:
            break
    return selected


def preflight(config: dict[str, Any], provider: str | None, model: str | None) -> int:
    """Fail fast when scoring is configured but cannot possibly work."""
    if not config["repository_count"]:
        print("Scoring preflight skipped: watchlist is empty.")
        return 0
    if not provider:
        raise ValueError(
            "Repositories are configured but scoring is disabled; "
            "set scoring.enabled: true or pass --provider."
        )
    options = dict(config["scoring"].get("options") or {})
    if model:
        options["model"] = model
    scorer = create_scorer(provider, options)
    checker = getattr(scorer, "check", None)
    if callable(checker):
        checker()
    print(f"Scoring preflight passed: {scorer.provider} / {scorer.model}")
    return 0


def merge_cached_scores(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for record in group:
            if isinstance(record, dict) and record.get("issue_id"):
                merged.setdefault(str(record["issue_id"]), record)
    return list(merged.values())


def write_output(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("build/discovery.json"))
    parser.add_argument("--output", type=Path, default=Path("build/scores.json"))
    parser.add_argument("--config", type=Path, default=Path("config/repos.yaml"))
    parser.add_argument("--existing-scores", type=Path, default=None)
    parser.add_argument("--existing-state", type=Path, default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate scoring configuration and endpoint reachability, then exit.",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
        settings = config["scoring"]
        provider = args.provider or (settings.get("provider") if settings.get("enabled") else None)
        if args.check:
            return preflight(config, provider, args.model)
        if not provider:
            print(
                "Scoring is disabled; set scoring.enabled: true in config/repos.yaml "
                "or pass --provider."
            )
            return 0

        options = dict(settings.get("options") or {})
        if args.model:
            options["model"] = args.model
        scorer = create_scorer(provider, options)

        if not args.input.is_file():
            raise ValueError(f"Discovery input not found: {args.input}")
        discovery = json.loads(args.input.read_text(encoding="utf-8"))
        issues = discovery.get("eligible_new_issues") if isinstance(discovery, dict) else None
        if not isinstance(issues, list):
            raise ValueError("Discovery input has no 'eligible_new_issues' list")
        state_records = load_state_records(args.existing_state)
        issues = new_scoring_candidates(
            issues,
            state_records,
            max_runs=settings["max_retry_runs"],
        )
        if args.limit is not None:
            issues = issues[:max(args.limit, 0)]
        deferred = 0
        cap = settings["max_new_issues_per_run"]
        if cap > 0 and len(issues) > cap:
            deferred = len(issues) - cap
            issues = cap_new_issues(issues, cap)

        retries = retry_candidates(
            discovery,
            state_records,
            max_runs=settings["max_retry_runs"],
            limit=settings["max_retry_issues_per_run"],
        )
        new_ids = {str(issue.get("issue_id")) for issue in issues if isinstance(issue, dict)}
        retries = [issue for issue in retries if str(issue.get("issue_id")) not in new_ids]
        issues = issues + retries

        existing_path = args.existing_scores
        if existing_path is None and args.output.is_file():
            existing_path = args.output
        existing = merge_cached_scores(
            load_existing_scores(existing_path),
            load_state_scores(args.existing_state),
        )

        now = datetime.now(timezone.utc)
        results = score_issues(
            issues,
            scorer,
            existing=existing,
            repo_descriptions=config["descriptions"],
            now=now,
        )
        errors = sum(1 for record in results if record.get("status") == "error")
        surfaced = sum(1 for record in results if record.get("surfaced"))
        write_output(args.output, {
            "schema_version": 1,
            "rubric_version": RUBRIC_VERSION,
            "generated_at": now.isoformat(),
            "scorer": {"provider": scorer.provider, "model": scorer.model},
            "results": results,
            "notes": [
                "Scores are advisory; deterministic eligibility is unchanged.",
                "Only unscored eligible issues and pending retries are sent to the model.",
                "New issues are capped by scoring.max_new_issues_per_run; overflow is deferred.",
                "Issues already scored with the current fingerprint are skipped before the cap.",
                "Failed scoring is recorded as status 'error' and never drops an issue.",
                "Failed issues are retried on later runs up to scoring.max_retry_runs.",
            ],
        })
        print(
            f"Completed: {len(results)} candidates ({len(retries)} retries, "
            f"{deferred} deferred), {surfaced} surfaced, {errors} errors. "
            f"Output: {args.output}"
        )
        return 0
    except (ScoringError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
