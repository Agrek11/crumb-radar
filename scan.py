#!/usr/bin/env python3
"""Discover GitHub issues and apply CrumbRadar's deterministic noise filters."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from classifiers import create_classifier

GRAPHQL_URL = "https://api.github.com/graphql"
PAGE_SIZE = 50
INACTIVITY_DAYS = 90
HIGH_COMMENT_COUNT = 15
SHORT_BODY_LENGTH = 150

ISSUE_FIELDS = """
  id number title url body state locked createdAt updatedAt closedAt
  comments { totalCount }
  assignees(first: 100) { nodes { login } pageInfo { hasNextPage } }
  labels(first: 100) { nodes { name } pageInfo { hasNextPage } }
  closedByPullRequestsReferences(first: 100) {
    nodes { number url state mergedAt }
    pageInfo { hasNextPage }
  }
  timelineItems(first: 100, itemTypes: [CROSS_REFERENCED_EVENT]) {
    nodes {
      ... on CrossReferencedEvent {
        willCloseTarget
        source { ... on PullRequest { number url state mergedAt } }
      }
    }
    pageInfo { hasNextPage }
  }
"""

ISSUES_QUERY = f"""
query($owner: String!, $name: String!, $cursor: String, $since: DateTime) {{
  repository(owner: $owner, name: $name) {{
    issues(first: {PAGE_SIZE}, after: $cursor, states: OPEN,
      orderBy: {{field: UPDATED_AT, direction: DESC}},
      filterBy: {{since: $since}}) {{
      nodes {{ {ISSUE_FIELDS} }}
      pageInfo {{ hasNextPage endCursor }}
    }}
  }}
}}
"""
ISSUE_BY_NUMBER_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    issue(number: $number) {{ {ISSUE_FIELDS} }}
  }}
}}
"""


class GitHubAPIError(RuntimeError):
    pass


def graphql(token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        GRAPHQL_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/vnd.github+json", "User-Agent": "crumb-radar"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise GitHubAPIError(
            f"GitHub HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GitHubAPIError(f"GitHub request failed: {exc}") from exc
    if result.get("errors") or not result.get("data"):
        raise GitHubAPIError(f"GitHub GraphQL error: {result.get('errors', 'no data')}")
    return result["data"]


def load_config(path: Path) -> list[str]:
    if not path.is_file():
        raise ValueError(f"Repository configuration not found: {path}")
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    repositories = config.get("repositories")
    if not isinstance(repositories, list):
        raise ValueError("config/repos.yaml must contain a 'repositories' list")
    if any(not isinstance(repo, str) or repo.count("/") != 1 for repo in repositories):
        if repositories:
            raise ValueError("Each repository must use owner/name format")
    if len(set(repositories)) != len(repositories):
        raise ValueError("Repository configuration contains duplicates")
    return repositories


def load_classification_config(path: Path) -> dict[str, Any]:
    """Read optional classifier settings; classification is disabled by default."""
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    settings = config.get("classification", {}) or {}
    if not isinstance(settings, dict):
        raise ValueError("'classification' configuration must be a mapping")
    if not settings.get("enabled", False):
        return {"enabled": False}
    provider = settings.get("provider")
    if not isinstance(provider, str) or not provider:
        raise ValueError("Enabled classification requires a provider name")
    options = settings.get("options", {}) or {}
    if not isinstance(options, dict):
        raise ValueError("classification.options must be a mapping")
    return {"enabled": True, "provider": provider, "options": options}


def annotate_classification(
    issue: dict[str, Any], classifier: Any
) -> dict[str, Any]:
    """Attach advisory classifier output; never change deterministic eligibility."""
    try:
        result = classifier.classify(issue)
        issue["classification"] = {
            "status": "completed",
            "label": result.label,
            "confidence": result.confidence,
            "provider": result.provider,
            "model": result.model,
            "details": result.details,
        }
    except Exception as exc:
        # Fail open: a provider outage must never discard a potentially useful issue.
        issue["classification"] = {
            "status": "error",
            "provider": getattr(classifier, "provider", "unknown"),
            "error": str(exc),
        }
    return issue


def linked_pull_requests(issue: dict[str, Any]) -> list[dict[str, Any]]:
    linked: dict[tuple[str, int], dict[str, Any]] = {}
    closing = issue.get("closedByPullRequestsReferences") or {}
    timeline = issue.get("timelineItems") or {}
    if closing.get("pageInfo", {}).get("hasNextPage") or timeline.get("pageInfo", {}).get("hasNextPage"):
        raise GitHubAPIError(
            f"Issue #{issue['number']} has more than 100 linked-PR references; "
            "refusing an incomplete eligibility decision"
        )
    for pr in closing.get("nodes", []):
        linked[(pr.get("url", ""), pr["number"])] = {
            "number": pr["number"], "url": pr.get("url"), "state": pr.get("state"),
            "merged": bool(pr.get("mergedAt")), "will_close_target": True,
        }
    for event in timeline.get("nodes", []):
        pr = (event or {}).get("source")
        if not pr or "number" not in pr:
            continue
        key = (pr.get("url", ""), pr["number"])
        linked[key] = {
            "number": pr["number"], "url": pr.get("url"), "state": pr.get("state"),
            "merged": bool(pr.get("mergedAt")),
            "will_close_target": bool(event.get("willCloseTarget")),
        }
    return list(linked.values())


def issue_record(repo: str, raw: dict[str, Any], now: datetime) -> dict[str, Any]:
    assignees = (raw.get("assignees") or {}).get("nodes", [])
    labels = [item["name"] for item in (raw.get("labels") or {}).get("nodes", [])]
    comments = (raw.get("comments") or {}).get("totalCount", 0)
    body = raw.get("body") or ""
    updated = datetime.fromisoformat(raw["updatedAt"].replace("Z", "+00:00"))
    age = max(0, (now - updated).days)
    normalized = {label.lower() for label in labels}
    return {
        "node_id": raw["id"], "issue_id": f"{repo}#{raw['number']}",
        "repo": repo, "number": raw["number"], "title": raw["title"],
        "url": raw["url"], "body": body, "state": raw["state"].lower(),
        "locked": raw["locked"], "created_at": raw["createdAt"],
        "updated_at": raw["updatedAt"], "closed_at": raw.get("closedAt"),
        "labels": labels, "assignees": [person["login"] for person in assignees],
        "comment_count": comments, "linked_prs": linked_pull_requests(raw),
        "signals": {
            "inactive_over_90_days": age > INACTIVITY_DAYS, "inactivity_days": age,
            "high_comment_count": comments > HIGH_COMMENT_COUNT,
            "short_body": len(body) < SHORT_BODY_LENGTH,
            "help_wanted": "help wanted" in normalized,
            "good_first_issue": "good first issue" in normalized,
        },
    }


def exclusion_reasons(issue: dict[str, Any]) -> list[str]:
    reasons = []
    if issue["state"] != "open":
        reasons.append("issue_closed")
    if issue["assignees"]:
        reasons.append("has_assignee")
    if issue["locked"]:
        reasons.append("issue_locked")
    if any(pr["state"] == "OPEN" for pr in issue["linked_prs"]):
        reasons.append("has_open_linked_pr")
    if any(pr["merged"] and pr["will_close_target"] for pr in issue["linked_prs"]):
        reasons.append("resolved_by_merged_pr")
    # Content-based spam detection is intentionally not guessed in v1.
    return reasons


def discover_issues(token: str, repo: str, mode: str, now: datetime) -> list[dict[str, Any]]:
    owner, name = repo.split("/", 1)
    cutoff = now - timedelta(days=30)
    since = cutoff.isoformat().replace("+00:00", "Z") if mode == "recent" else None
    cursor, records = None, []
    while True:
        data = graphql(token, ISSUES_QUERY, {
            "owner": owner, "name": name, "cursor": cursor, "since": since,
        })
        repository = data.get("repository")
        if repository is None:
            raise GitHubAPIError(f"Repository not accessible or not found: {repo}")
        connection = repository["issues"]
        for raw in connection["nodes"]:
            for field in ("assignees", "labels", "closedByPullRequestsReferences", "timelineItems"):
                if (raw.get(field) or {}).get("pageInfo", {}).get("hasNextPage"):
                    raise GitHubAPIError(
                        f"Issue #{raw['number']} has more than 100 {field}; "
                        "refusing incomplete issue metadata"
                    )
            item = issue_record(repo, raw, now)
            if mode == "recent":
                created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
                updated = datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))
                if created < cutoff and updated < cutoff:
                    continue
            records.append(item)
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return records
        cursor = page["endCursor"]
        if not cursor:
            raise GitHubAPIError(f"GitHub returned hasNextPage without a cursor for {repo}")


def refresh_existing_issues(
    token: str, existing: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    refreshed = []
    for previous in existing:
        owner, name = previous["repo"].split("/", 1)
        data = graphql(token, ISSUE_BY_NUMBER_QUERY, {
            "owner": owner, "name": name, "number": int(previous["number"]),
        })
        repository = data.get("repository")
        current = repository.get("issue") if repository else None
        if current is None:
            refreshed.append({**previous, "state": "not_found", "missing_from_github": True})
        else:
            item = issue_record(previous["repo"], current, now)
            item["missing_from_github"] = False
            item["lifecycle_exclusion_reasons"] = exclusion_reasons(item)
            refreshed.append(item)
    return refreshed


def write_output(path: Path, output: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("recent", "all"), default="recent")
    parser.add_argument("--config", type=Path, default=Path("config/repos.yaml"))
    parser.add_argument("--existing-issues", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=Path("build/discovery.json"))
    args = parser.parse_args()
    try:
        repositories = load_config(args.config)
        now = datetime.now(timezone.utc)
        if not repositories:
            write_output(args.output, {
                "schema_version": 1, "generated_at": now.isoformat(),
                "discovery_mode": args.mode, "repositories_scanned": [],
                "eligible_new_issues": [], "excluded_issues": [],
                "refreshed_existing_issues": [],
                "notes": ["No repositories configured; safe no-op.",
                          "Optional one-shot classification is disabled unless configured."],
            })
            print("No repositories configured; discovery is a safe no-op.")
            return 0

        classification_config = load_classification_config(args.config)
        classifier = (
            create_classifier(
                classification_config["provider"], classification_config.get("options")
            )
            if classification_config["enabled"] else None
        )

        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        eligible, excluded = [], []
        for repo in repositories:
            print(f"Discovering {repo} ({args.mode})")
            for issue in discover_issues(token, repo, args.mode, now):
                reasons = exclusion_reasons(issue)
                if reasons:
                    excluded.append({"issue_id": issue["issue_id"], "reasons": reasons})
                else:
                    issue["eligible"] = True
                    issue["exclusion_reasons"] = []
                    if classifier is not None:
                        annotate_classification(issue, classifier)
                    eligible.append(issue)

        existing = []
        if args.existing_issues and args.existing_issues.exists():
            loaded = json.loads(args.existing_issues.read_text(encoding="utf-8"))
            existing = loaded.get("issues", loaded) if isinstance(loaded, dict) else loaded
        refreshed = refresh_existing_issues(token, existing, now) if existing else []
        write_output(args.output, {
            "schema_version": 1, "generated_at": now.isoformat(),
            "discovery_mode": args.mode, "repositories_scanned": repositories,
            "eligible_new_issues": eligible, "excluded_issues": excluded,
            "refreshed_existing_issues": refreshed,
            "notes": [
                "Optional one-shot classification runs only after deterministic hard filters.",
                "Classifier output is advisory and never changes deterministic eligibility.",
                "Existing issue refresh accepts --existing-issues; Phase 4 will connect persisted dashboard state.",
            ],
        })
        print(f"Completed: {len(eligible)} eligible, {len(excluded)} excluded, "
              f"{len(refreshed)} existing refreshed. Output: {args.output}")
        return 0
    except (ValueError, GitHubAPIError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
