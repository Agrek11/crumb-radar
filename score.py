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

from scoring import create_scorer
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
    }
    if scoring["enabled"] and (
        not isinstance(scoring["provider"], str) or not scoring["provider"]
    ):
        raise ValueError("Enabled scoring requires a provider name")

    descriptions: dict[str, str] = {}
    repositories = config.get("repositories") or []
    if isinstance(repositories, list):
        for entry in repositories:
            if not isinstance(entry, dict):
                continue
            name, description = entry.get("repo"), entry.get("description")
            if isinstance(name, str) and isinstance(description, str) and description.strip():
                descriptions[name] = description.strip()
    return {"scoring": scoring, "descriptions": descriptions}


def load_existing_scores(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    loaded = json.loads(path.read_text(encoding="utf-8"))
    results = loaded.get("results") if isinstance(loaded, dict) else loaded
    if not isinstance(results, list):
        raise ValueError("Existing scores file must contain a 'results' list")
    return results


def load_state_scores(path: Path | None) -> list[dict[str, Any]]:
    """Reuse previously scored issues from the Phase 4 state file."""
    if path is None or not path.is_file():
        return []
    loaded = json.loads(path.read_text(encoding="utf-8"))
    issues = loaded.get("issues") if isinstance(loaded, dict) else loaded
    if not isinstance(issues, list):
        raise ValueError("State file must contain an 'issues' list")
    records = []
    for item in issues:
        if not isinstance(item, dict) or item.get("scoring_status") != "scored":
            continue
        if not isinstance(item.get("scores"), dict):
            continue
        record = {key: item.get(key) for key in STATE_SCORE_FIELDS}
        record["scored_at"] = item.get("last_scored_at")
        record["status"] = "scored"
        records.append(record)
    return records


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
    args = parser.parse_args()

    try:
        config = load_config(args.config)
        settings = config["scoring"]
        provider = args.provider or (settings.get("provider") if settings.get("enabled") else None)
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
        if args.limit is not None:
            issues = issues[:max(args.limit, 0)]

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
                "Only newly discovered eligible issues are scored.",
                "Unchanged issues are reused from the existing scores file.",
                "Failed scoring is recorded as status 'error' and never drops an issue.",
            ],
        })
        print(
            f"Completed: {len(results)} candidates, {surfaced} surfaced, "
            f"{errors} errors. Output: {args.output}"
        )
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
