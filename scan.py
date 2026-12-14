#!/usr/bin/env python3
"""Discover GitHub issues and apply CrumbRadar's deterministic noise filters."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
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
MAX_ATTEMPTS = 4
MAX_BACKOFF_SECONDS = 60.0
REQUEST_INTERVAL_SECONDS = 0.6
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
RETRYABLE_GRAPHQL_ERRORS = frozenset({"RATE_LIMITED", "SECONDARY_RATE_LIMIT"})
REFRESH_BATCH_SIZE = 20
CONNECTION_FIELDS = (
    "assignees",
    "labels",
    "closedByPullRequestsReferences",
    "timelineItems",
)

ISSUE_FIELDS = """
  id number title url body state locked createdAt updatedAt closedAt
  comments { totalCount }
  assignees(first: 100) { nodes { login } pageInfo { hasNextPage } }
  labels(first: 100) { nodes { name } pageInfo { hasNextPage } }
  closedByPullRequestsReferences(first: 100) {
    nodes { number url state mergedAt }
    pageInfo { hasNextPage endCursor }
  }
  timelineItems(first: 100, itemTypes: [CROSS_REFERENCED_EVENT]) {
    nodes {
      ... on CrossReferencedEvent {
        willCloseTarget
        source { ... on PullRequest { number url state mergedAt } }
      }
    }
    pageInfo { hasNextPage endCursor }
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


class GitHubAPIError(RuntimeError):
    pass


def _retryable_errors(result: dict[str, Any]) -> bool:
    """Return True when GraphQL reported a transient rate-limit condition."""
    for error in result.get("errors") or []:
        extensions = error.get("extensions") or {}
        if error.get("type") in RETRYABLE_GRAPHQL_ERRORS:
            return True
        if extensions.get("code") in RETRYABLE_GRAPHQL_ERRORS:
            return True
    return False


def _retry_delay(attempt: int, headers: Any = None) -> float:
    """Prefer server-advertised waits, then fall back to exponential backoff."""
    headers = headers or {}
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        try:
            return min(float(retry_after), MAX_BACKOFF_SECONDS)
        except (TypeError, ValueError):
            pass
    reset = headers.get("X-RateLimit-Reset")
    if reset is not None:
        try:
            wait = float(reset) - time.time()
        except (TypeError, ValueError):
            wait = 0
        if wait > 0:
            return min(wait, MAX_BACKOFF_SECONDS)
    return min(2.0 ** attempt, MAX_BACKOFF_SECONDS)


_last_request_at = 0.0


def _pace() -> None:
    """Keep GitHub requests below secondary-rate-limit bursts."""
    global _last_request_at
    if REQUEST_INTERVAL_SECONDS <= 0:
        return
    now = time.monotonic()
    if _last_request_at:
        wait = REQUEST_INTERVAL_SECONDS - (now - _last_request_at)
        if wait > 0:
            time.sleep(wait)
    _last_request_at = time.monotonic()


def graphql(token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Run a GraphQL call, retrying transient GitHub failures with backoff."""
    last_error = "unknown error"
    for attempt in range(MAX_ATTEMPTS):
        final_attempt = attempt == MAX_ATTEMPTS - 1
        _pace()
        request = urllib.request.Request(
            GRAPHQL_URL,
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                     "Accept": "application/vnd.github+json", "User-Agent": "crumb-radar"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
                headers = response.headers
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            secondary = exc.code == 403 and "rate limit" in detail.lower()
            if (exc.code not in RETRYABLE_HTTP_STATUS and not secondary) or final_attempt:
                raise GitHubAPIError(f"GitHub HTTP {exc.code}: {detail}") from exc
            last_error = f"GitHub HTTP {exc.code}: {detail}"
            delay = _retry_delay(attempt, exc.headers)
            if secondary:
                delay = max(delay, 30.0)
            time.sleep(delay)
            continue
        except (urllib.error.URLError, TimeoutError) as exc:
            if final_attempt:
                raise GitHubAPIError(f"GitHub request failed: {exc}") from exc
            last_error = f"GitHub request failed: {exc}"
            time.sleep(_retry_delay(attempt))
            continue

        try:
            result = json.loads(body)
        except ValueError as exc:
            if final_attempt:
                raise GitHubAPIError(f"GitHub returned invalid JSON: {exc}") from exc
            last_error = f"GitHub returned invalid JSON: {exc}"
            time.sleep(_retry_delay(attempt, headers))
            continue

        if result.get("errors") and _retryable_errors(result):
            last_error = f"GitHub GraphQL error: {result['errors']}"
            if final_attempt:
                raise GitHubAPIError(last_error)
            time.sleep(_retry_delay(attempt, headers))
            continue
        if result.get("errors") or not result.get("data"):
            raise GitHubAPIError(f"GitHub GraphQL error: {result.get('errors', 'no data')}")
        return result["data"]
    raise GitHubAPIError(last_error)


def _repository_name(entry: Any) -> Any:
    """Accept either 'owner/name' or a mapping with a 'repo' key."""
    if isinstance(entry, dict):
        return entry.get("repo")
    return entry


def load_config(path: Path) -> list[str]:
    if not path.is_file():
        raise ValueError(f"Repository configuration not found: {path}")
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    repositories = config.get("repositories")
    if not isinstance(repositories, list):
        raise ValueError("config/repos.yaml must contain a 'repositories' list")
    names = [_repository_name(entry) for entry in repositories]
    invalid = [
        name for name in names
        if not isinstance(name, str) or name.count("/") != 1
    ]
    if invalid:
        raise ValueError(
            "Each repository must use owner/name format; invalid: "
            + ", ".join(repr(name) for name in invalid)
        )
    if len(set(names)) != len(names):
        raise ValueError("Repository configuration contains duplicates")
    return names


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


CONNECTION_PAGE_QUERIES = {
    "closedByPullRequestsReferences": """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 100, after: $cursor) {
        nodes { number url state mergedAt }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""",
    "timelineItems": """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      timelineItems(first: 100, after: $cursor,
        itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          ... on CrossReferencedEvent {
            willCloseTarget
            source { ... on PullRequest { number url state mergedAt } }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
""",
}


def _complete_connection(
    token: str,
    repo: str,
    number: int,
    field: str,
    connection: dict[str, Any],
) -> dict[str, Any]:
    """Follow pagination for nested connections that can exceed 100 entries."""
    query = CONNECTION_PAGE_QUERIES[field]
    owner, name = repo.split("/", 1)
    nodes = list(connection.get("nodes") or [])
    page = connection.get("pageInfo") or {}
    while page.get("hasNextPage"):
        cursor = page.get("endCursor")
        if not cursor:
            raise GitHubAPIError(
                f"GitHub returned hasNextPage without a cursor for {field} "
                f"on {repo}#{number}"
            )
        data = graphql(token, query, {
            "owner": owner, "name": name, "number": number, "cursor": cursor,
        })
        issue = (data.get("repository") or {}).get("issue")
        if issue is None:
            raise GitHubAPIError(f"Issue not found while paginating {repo}#{number}")
        page_connection = issue.get(field) or {}
        nodes.extend(page_connection.get("nodes") or [])
        page = page_connection.get("pageInfo") or {}
    return {
        **connection,
        "nodes": nodes,
        "pageInfo": {"hasNextPage": False, "endCursor": page.get("endCursor")},
    }


def _ensure_complete_metadata(
    token: str, raw: dict[str, Any], repo: str
) -> None:
    """Complete paginated nested connections so eligibility sees every entry."""
    for field in CONNECTION_FIELDS:
        connection = raw.get(field) or {}
        if not connection.get("pageInfo", {}).get("hasNextPage"):
            continue
        if field in CONNECTION_PAGE_QUERIES:
            raw[field] = _complete_connection(
                token, repo, raw["number"], field, connection
            )
            continue
        raise GitHubAPIError(
            f"Issue #{raw['number']} in {repo} has more than 100 {field} entries; "
            "refusing incomplete issue metadata"
        )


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
            _ensure_complete_metadata(token, raw, repo)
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


def _refresh_query(numbers: list[int]) -> str:
    aliases = "\n".join(
        f"    issue_{number}: issue(number: {number}) {{ {ISSUE_FIELDS} }}"
        for number in numbers
    )
    return f"""
query($owner: String!, $name: String!) {{
  repository(owner: $owner, name: $name) {{
{aliases}
  }}
}}
"""


def _group_existing_issues(
    existing: list[dict[str, Any]],
) -> dict[str, dict[int, dict[str, Any]]]:
    grouped: dict[str, dict[int, dict[str, Any]]] = {}
    for previous in existing:
        try:
            repo = previous["repo"]
            if not isinstance(repo, str) or repo.count("/") != 1:
                raise ValueError("repository must use owner/name format")
            number = int(previous["number"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid existing issue entry: {previous!r} ({exc})") from exc
        grouped.setdefault(repo, {}).setdefault(number, previous)
    return grouped


def refresh_existing_issues(
    token: str, existing: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """Refresh known issues using batched alias queries instead of one call each."""
    refreshed: list[dict[str, Any]] = []
    for repo, numbers in _group_existing_issues(existing).items():
        owner, name = repo.split("/", 1)
        ordered = sorted(numbers)
        for start in range(0, len(ordered), REFRESH_BATCH_SIZE):
            chunk = ordered[start:start + REFRESH_BATCH_SIZE]
            data = graphql(token, _refresh_query(chunk), {"owner": owner, "name": name})
            repository = data.get("repository")
            if repository is None:
                raise GitHubAPIError(f"Repository not accessible or not found: {repo}")
            for number in chunk:
                previous = numbers[number]
                current = repository.get(f"issue_{number}")
                if current is None:
                    refreshed.append(
                        {**previous, "state": "not_found", "missing_from_github": True}
                    )
                    continue
                _ensure_complete_metadata(token, current, repo)
                item = issue_record(repo, current, now)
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

        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")

        classification_config = load_classification_config(args.config)
        classifier = (
            create_classifier(
                classification_config["provider"], classification_config.get("options")
            )
            if classification_config["enabled"] else None
        )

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
            if not isinstance(existing, list):
                raise ValueError("--existing-issues must contain a list of issues")
        # Issues discovered in this run are already current; refreshing them again
        # would duplicate entries in the output.
        discovered_ids = {issue["issue_id"] for issue in eligible}
        pending = [
            item for item in existing
            if not isinstance(item, dict)
            or f"{item.get('repo')}#{item.get('number')}" not in discovered_ids
        ]
        refreshed = refresh_existing_issues(token, pending, now) if pending else []
        write_output(args.output, {
            "schema_version": 1, "generated_at": now.isoformat(),
            "discovery_mode": args.mode, "repositories_scanned": repositories,
            "eligible_new_issues": eligible, "excluded_issues": excluded,
            "refreshed_existing_issues": refreshed,
            "notes": [
                "Optional one-shot classification runs only after deterministic hard filters.",
                "Classifier output is advisory and never changes deterministic eligibility.",
                "Existing issue refresh accepts --existing-issues; Phase 4 will connect persisted dashboard state.",
                "Transient GitHub failures (429/5xx and rate-limit errors) are retried with backoff.",
                "Existing issues already discovered in this run are refreshed once, not duplicated.",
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
