#!/usr/bin/env python3
"""Merge discovery and scores into durable state and dashboard data."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
RETAIN_DAYS = 7
MAX_STATE_ISSUES = 2000

TERMINAL_REASONS = {
    "has_assignee": "assigned",
    "issue_locked": "locked",
    "has_open_linked_pr": "linked_pr",
    "resolved_by_merged_pr": "merged_pr",
}
TERMINAL_STATUSES = frozenset({"closed", "assigned", "locked", "linked_pr", "merged_pr", "missing"})

SCORE_FIELDS = (
    "scores", "total", "surfaced", "effort", "why_crumb", "needs_gpu",
    "gpu_notes", "red_flags", "provider", "model", "rubric_version", "fingerprint",
)

DASHBOARD_FIELDS = (
    "issue_id", "repo", "number", "title", "url", "status", "total", "scores",
    "effort", "why_crumb", "needs_gpu", "gpu_notes", "red_flags", "labels",
    "comment_count", "first_seen", "last_seen", "closed_at", "lifecycle_reasons",
    "last_scored_at", "provider", "model", "rubric_version",
)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _new_record(issue: dict[str, Any], now_iso: str) -> dict[str, Any]:
    return {
        "issue_id": issue.get("issue_id"),
        "repo": issue.get("repo"),
        "number": issue.get("number"),
        "title": issue.get("title"),
        "url": issue.get("url"),
        "labels": list(issue.get("labels") or []),
        "signals": dict(issue.get("signals") or {}),
        "comment_count": issue.get("comment_count"),
        "first_seen": now_iso,
        "last_seen": now_iso,
        "status": "open",
        "closed_at": None,
        "lifecycle_reasons": [],
        "scores": None,
        "total": None,
        "surfaced": False,
        "effort": None,
        "why_crumb": None,
        "needs_gpu": False,
        "gpu_notes": "",
        "red_flags": [],
        "provider": None,
        "model": None,
        "rubric_version": None,
        "fingerprint": None,
        "last_scored_at": None,
        "scoring_status": None,
    }


def _merge_metadata(record: dict[str, Any], issue: dict[str, Any]) -> None:
    for key in ("repo", "number", "title", "url", "comment_count"):
        value = issue.get(key)
        if value is not None:
            record[key] = value
    if isinstance(issue.get("labels"), list):
        record["labels"] = list(issue["labels"])
    if isinstance(issue.get("signals"), dict):
        record["signals"] = dict(issue["signals"])


def status_from_issue(issue: dict[str, Any]) -> str:
    """Map a discovery/refresh record to a lifecycle status."""
    if issue.get("missing_from_github") or issue.get("state") == "not_found":
        return "missing"
    if str(issue.get("state")).lower() != "open":
        return "closed"
    for reason in issue.get("lifecycle_exclusion_reasons") or []:
        if reason in TERMINAL_REASONS:
            return TERMINAL_REASONS[reason]
    return "open"


def _close_clock(record: dict[str, Any], now_iso: str) -> None:
    if not record.get("closed_at"):
        record["closed_at"] = now_iso


def _apply_refresh(
    records: dict[str, dict[str, Any]],
    refreshed: list[Any],
    scores_by_id: dict[str, dict[str, Any]],
    now_iso: str,
) -> None:
    for issue in refreshed:
        if not isinstance(issue, dict) or not issue.get("issue_id"):
            continue
        issue_id = str(issue["issue_id"])
        record = records.get(issue_id) or _new_record(issue, now_iso)
        _merge_metadata(record, issue)
        record["last_seen"] = now_iso
        status = status_from_issue(issue)
        record["status"] = status
        record["lifecycle_reasons"] = list(issue.get("lifecycle_exclusion_reasons") or [])
        if status == "open":
            record["closed_at"] = None
        elif status == "closed":
            record["closed_at"] = issue.get("closed_at") or record.get("closed_at") or now_iso
        else:
            _close_clock(record, now_iso)
        scored = scores_by_id.get(issue_id)
        if isinstance(scored, dict):
            _attach_score(record, scored)
        records[issue_id] = record


def _attach_score(record: dict[str, Any], scored: dict[str, Any]) -> None:
    if scored.get("status") != "scored" or not isinstance(scored.get("scores"), dict):
        record["scoring_status"] = "error"
        record["scoring_error"] = scored.get("error")
        record["scoring_attempts"] = int(record.get("scoring_attempts") or 0) + 1
        return
    for key in SCORE_FIELDS:
        record[key] = scored.get(key)
    record["scoring_status"] = "scored"
    record["last_scored_at"] = scored.get("scored_at")
    record.pop("scoring_error", None)
    record.pop("scoring_attempts", None)


def _apply_new(
    records: dict[str, dict[str, Any]],
    issues: list[Any],
    scores_by_id: dict[str, dict[str, Any]],
    now_iso: str,
) -> None:
    for issue in issues:
        if not isinstance(issue, dict) or not issue.get("issue_id"):
            continue
        issue_id = str(issue["issue_id"])
        record = records.get(issue_id) or _new_record(issue, now_iso)
        _merge_metadata(record, issue)
        record["last_seen"] = now_iso
        record["status"] = "open"
        record["closed_at"] = None
        record["lifecycle_reasons"] = list(issue.get("exclusion_reasons") or [])
        scored = scores_by_id.get(issue_id)
        if isinstance(scored, dict):
            _attach_score(record, scored)
        records[issue_id] = record


def _apply_exclusions(
    records: dict[str, dict[str, Any]], excluded: list[Any], now_iso: str
) -> None:
    for entry in excluded:
        if not isinstance(entry, dict):
            continue
        record = records.get(str(entry.get("issue_id")))
        if record is None:
            continue
        reasons = list(entry.get("reasons") or [])
        record["last_seen"] = now_iso
        record["lifecycle_reasons"] = reasons
        status = "open"
        for reason in reasons:
            if reason in TERMINAL_REASONS:
                status = TERMINAL_REASONS[reason]
                break
        record["status"] = status
        if status == "open":
            record["closed_at"] = None
        else:
            _close_clock(record, now_iso)


def apply_retention(
    records: dict[str, dict[str, Any]], now: datetime, retain_days: int = RETAIN_DAYS
) -> dict[str, dict[str, Any]]:
    kept: dict[str, dict[str, Any]] = {}
    for issue_id, record in records.items():
        if record.get("status") in TERMINAL_STATUSES:
            clock = _parse_ts(record.get("closed_at")) or _parse_ts(record.get("last_seen"))
            if clock is not None and now - clock >= timedelta(days=retain_days):
                continue
        kept[issue_id] = record
    return kept


def _eviction_key(record: dict[str, Any]) -> tuple[Any, ...]:
    terminal = 0 if record.get("status") in TERMINAL_STATUSES else 1
    total = record.get("total")
    if not isinstance(total, (int, float)):
        total = -1
    clock = _parse_ts(record.get("closed_at")) or _parse_ts(record.get("last_seen"))
    return (terminal, total, clock.timestamp() if clock else 0.0, str(record.get("issue_id")))


def enforce_cap(
    records: dict[str, dict[str, Any]], cap: int = MAX_STATE_ISSUES
) -> dict[str, dict[str, Any]]:
    if len(records) <= cap:
        return records
    ordered = sorted(records.items(), key=lambda item: _eviction_key(item[1]))
    return dict(ordered[-(cap):])


def _dashboard_record(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in DASHBOARD_FIELDS}


def _sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
    total = record.get("total")
    if not isinstance(total, (int, float)):
        total = -1
    seen = _parse_ts(record.get("last_seen"))
    return (-total, -(seen.timestamp() if seen else 0.0), str(record.get("issue_id")))


def build_dashboard(records: dict[str, dict[str, Any]], now: datetime) -> dict[str, Any]:
    visible = [
        _dashboard_record(record)
        for record in records.values()
        if record.get("surfaced") or record.get("status") in TERMINAL_STATUSES
    ]
    visible.sort(key=_sort_key)
    pending = sum(
        1
        for record in records.values()
        if record.get("status") == "open" and record.get("scoring_status") != "scored"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "count": len(visible),
        "pending": pending,
        "issues": visible,
    }


def consolidate(
    discovery: dict[str, Any],
    scores: dict[str, Any],
    state: dict[str, Any],
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge new work into previous state; return (state, dashboard)."""
    moment = now or datetime.now(timezone.utc)
    now_iso = moment.isoformat()

    records: dict[str, dict[str, Any]] = {}
    for item in state.get("issues") or []:
        if isinstance(item, dict) and item.get("issue_id"):
            records[str(item["issue_id"])] = dict(item)

    scores_by_id: dict[str, dict[str, Any]] = {}
    for result in scores.get("results") or []:
        if isinstance(result, dict) and result.get("issue_id"):
            scores_by_id[str(result["issue_id"])] = result

    _apply_refresh(
        records,
        discovery.get("refreshed_existing_issues") or [],
        scores_by_id,
        now_iso,
    )
    _apply_new(records, discovery.get("eligible_new_issues") or [], scores_by_id, now_iso)
    _apply_exclusions(records, discovery.get("excluded_issues") or [], now_iso)

    records = enforce_cap(apply_retention(records, moment))
    state_out = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now_iso,
        "issues": sorted(records.values(), key=lambda r: str(r.get("issue_id"))),
    }
    return state_out, build_dashboard(records, moment)


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "issues": []}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("issues"), list):
        raise ValueError(f"State file must contain an 'issues' list: {path}")
    return loaded


def load_optional_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return loaded


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discovery", type=Path, default=Path("build/discovery.json"))
    parser.add_argument("--scores", type=Path, default=Path("build/scores.json"))
    parser.add_argument("--state", type=Path, default=Path("state.json"))
    parser.add_argument("--data", type=Path, default=Path("docs/data.json"))
    args = parser.parse_args()

    try:
        if not args.discovery.is_file():
            raise ValueError(f"Discovery input not found: {args.discovery}")
        discovery = load_optional_json(args.discovery)
        state = load_state(args.state)
        scores = load_optional_json(args.scores)

        state_out, dashboard = consolidate(discovery, scores, state)
        write_json(args.state, state_out)
        write_json(args.data, dashboard)

        dropped = len(state.get("issues") or []) + len(
            discovery.get("eligible_new_issues") or []
        ) - len(state_out["issues"])
        print(
            f"Consolidated: {len(state_out['issues'])} tracked, "
            f"{dashboard['count']} on dashboard, {max(dropped, 0)} removed. "
            f"State: {args.state} Data: {args.data}"
        )
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
