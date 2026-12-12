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
  timelineItems(first: 100, itemTypes: [CROSS_REFERENCED_EVENT]) {
    nodes {
      ... on CrossReferencedEvent {
        willCloseTarget
        source {
          ... on PullRequest { number url state mergedAt }
        }
      }
    }
    pageInfo { hasNextPage }
  }
"""

ISSUES_QUERY = f"""
query($owner: String!, $name: String!, $cursor: String, $since: DateTime) {{
  repository(owner: $owner, name: $name) {{
    issues(
      first: {PAGE_SIZE}, after: $cursor, states: OPEN,
      orderBy: {{field: UPDATED_AT, direction: DESC}},
      filterBy: {{since: $since}}
    ) {{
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
    payload = json.dumps({"query": query, "variables": variables}).encode()
    request = urllib.request.Request(
        GRAPHQL_URL, data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
            "User-Agent": "crumb-radar",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise GitHubAPIError(f"GitHub HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GitHubAPIError(f"GitHub request failed: {exc}") from exc

    if result.get("errors"):
        raise GitHubAPIError(f"GitHub GraphQL errors: {result['errors']}")
    if not result.get("data"):
        raise GitHubAPIError("GitHub GraphQL returned no data")
    return result["data"]


def load_config(path: Path) -> list[str]:
    if not path.is_file():
        raise ValueError(f"Repository configuration not found: {path}")
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    repositories = config.get("repositories")
    if not isinstance(repositories, list):
        raise ValueError("config/repos.yaml must contain a 'repositories' list")
    if not repositories:
        return []
    if any(not isinstance(repo, str) or repo.count("/") != 1 for repo in repositories):
        raise ValueError("Each repository must use owner/name format")
    if len(set(repositories)) != len(repositories):
        raise ValueError("Repository configuration contains duplicates")
    return repositories


def linked_pull_requests(issue: dict[str, Any]) -> list[dict[str, Any]]:
    linked: dict[tuple[str, int], dict[str, Any]] = {}
    timeline = issue.get("timelineItems") or {}
    if timeline.get("pageInfo", {}).get("hasNextPage"):
        raise GitHubAPIError(
            f"Issue #{issue['number']} has more than 100 cross-reference events; "
            "refusing to make an incomplete linked-PR decision"
        )
    for event in timeline.get("nodes", []):
        pr = (event or {}).get("source")
        if not pr or "number" not in pr:
            continue
        linked[(pr.get("url", ""), pr["number"])] = {
            "number": pr["number"],
            "url": pr.get("url"),
            "state": pr.get("state"),
            "merged": bool(pr.get("mergedAt")),
            "will_close_target": bool(event.get("willCloseTarget")),
        }
    return list(linked.values())


def issue_record(repo: str, issue: dict[str, Any], now: datetime) -> dict[str, Any]:
    assignees = (issue.get("assignees") or {}).get("nodes", [])
    labels = [item["name"] for item in (issue.get("labels") or {}).get("nodes", [])]
    comment_count = (issue.get("comments") or {}).get("totalCount", 0)
    body = issue.get("body") or ""
    updated_at = datetime.fromisoformat(issue["updatedAt"].replace("Z", "+00:00"))
    inactivity_days = max(0, (now - updated_at).days)
    linked_prs = linked_pull_requests(issue)
    normalized_labels = {label.lower() for label in labels}
    return {
        "node_id": issue["id"],
        "issue_id": f"{repo}#{issue['number']}",
        "repo": repo,
        "number": issue["number"],
        "title": issue["title"],
        "url": issue["url"],
        "body": body,
        "state": issue["state"].lower(),
        "locked": issue["locked"],
        "created_at": issue["createdAt"],
        "updated_at": issue["updatedAt"],
        "closed_at": issue.get("closedAt"),
        "labels": labels,
        "assignees": [person["login"] for person in assignees],
        "comment_count": comment_count,
        "linked_prs": linked_prs,
        "signals": {
            "inactive_over_90_days": inactivity_days > INACTIVITY_DAYS,
            "inactivity_days": inactivity_days,
            "high_comment_count": comment_count > HIGH_COMMENT_COUNT,
            "short_body": len(body) < SHORT_BODY_LENGTH,
            "help_wanted": "help wanted" in normalized_labels,
            "good_first_issue": "good first issue" in normalized_labels,
        },
    }


def exclusion_reasons(issue: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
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
    since = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z") if mode == "recent" else None
    cursor = None
    records: list[dict[str, Any]] = []
    while True:
        data = graphql(token, ISSUES_QUERY, {
            "owner": owner, "name": name, "cursor": cursor, "since": since,
        })
        repository = data.get("repository")
        if repository is None:
            raise GitHubAPIError(f"Repository not accessible or not found: {repo}")
        connection = repository["issues"]
        for raw_issue in connection["nodes"]:
            if (raw_issue.get("assignees") or {}).get("pageInfo", {}).get("hasNextPage"):
                raise GitHubAPIError(f"Issue #{raw_issue['number']} has more than 100 assignees")
            if (raw_issue.get("labels") or {}).get("pageInfo", {}).get("hasNextPage"):
                raise GitHubAPIError(f"Issue #{raw_issue['number']} has more than 100 labels")
            record = issue_record(repo, raw_issue, now)
            if mode == "recent":
                created = datetime.fromisoformat(record["created_at"].replace("Z", "+00:00"))
                updated = datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00"))
                cutoff = now - timedelta(days=30)
                if created < cutoff and updated < cutoff:
                    continue
            records.append(record)
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            break
        cursor = page["endCursor"]
        if not cursor:
            raise GitHubAPIError(f"GitHub returned hasNextPage without a cursor for {repo}")
    return records


def refresh_existing_issues(
    token: str, existing_issues: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    refreshed = []
    for previous in existing_issues:
        owner, name = previous["repo"].split("/", 1)
        data = graphql(token, ISSUE_BY_NUMBER_QUERY, {
            "owner": owner, "name": name, "number": int(previous["number"]),
        })
        repository = data.get("repository")
        current = repository.get("issue") if repository else None
        if current is None:
            item = {**previous, "state": "not_found", "missing_from_github": True}
        else:
            item = issue_record(previous["repo"], current, now)
            item["missing_from_github"] = False
            item["lifecycle_exclusion_reasons"] = exclusion_reasons(item)
        refreshed.append(item)
    return refreshed


def load_existing(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("issues", data) if isinstance(data, dict) else data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("recent", "all"), default="recent")
    parser.add_argument("--config", type=Path, default=Path("config/repos.yaml"))
    parser.add_argument("--existing-issues", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=Path("build/discovery.json"))
    args = parser.parse_args()

    try:
        repositories = load_config(args.config)
        if not repositories:
            print("No repositories configured; discovery is a safe no-op.")
            return 0
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")

        now = datetime.now(timezone.utc)
        new_eligible: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for repo in repositories:
            print(f"Discovering {repo} ({args.mode})")
            for issue in discover_issues(token, repo, args.mode, now):
                reasons = exclusion_reasons(issue)
                if reasons:
                    excluded.append({"issue_id": issue["issue_id"], "reasons": reasons})
                else:
                    issue["eligible"] = True
                    issue["exclusion_reasons"] = []
                    new_eligible.append(issue)

        existing = load_existing(args.existing_issues)
        refreshed = refresh_existing_issues(token, existing, now) if existing else []
        output = {
            "schema_version": 1,
            "generated_at": now.isoformat(),
            "discovery_mode": args.mode,
            "repositories_scanned": repositories,
            "eligible_new_issues": new_eligible,
            "excluded_issues": excluded,
            "refreshed_existing_issues": refreshed,
            "notes": [
                "Jev classification is deferred; no model calls are made.",
                "Content-based spam detection is not automated in this version.",
                "Existing issue refresh runs when --existing-issues is supplied; Phase 4 will provide persisted dashboard state.",
            ],
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        print(
            f"Completed: {len(new_eligible)} eligible, {len(excluded)} excluded, "
            f"{len(refreshed)} existing refreshed. Output: {args.output}"
        )
        return 0
    except (ValueError, GitHubAPIError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
