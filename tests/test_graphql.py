import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch

import scan

# Keep the request pacer out of unit-test timing while preserving its production
# behavior for the two dedicated pacing assertions below.
scan.REQUEST_INTERVAL_SECONDS = 0


def raw_issue(number=42, **overrides):
    data = {
        "id": f"I_{number}", "number": number,
        "title": "Intermittent cache accounting bug",
        "url": f"https://github.com/acme/project/issues/{number}",
        "body": "A sufficiently detailed issue body describing an intermittent backend failure.",
        "state": "OPEN", "locked": False,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z", "closedAt": None,
        "comments": {"totalCount": 2},
        "assignees": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "closedByPullRequestsReferences": {
            "nodes": [], "pageInfo": {"hasNextPage": False}
        },
        "timelineItems": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }
    data.update(overrides)
    return data


class FakeResponse:
    def __init__(self, payload, headers=None):
        self._body = json.dumps(payload).encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def http_error(code, body=b"service unavailable", headers=None):
    return urllib.error.HTTPError(
        "https://api.github.com/graphql", code, "error", headers or {}, io.BytesIO(body)
    )


class RetryDelayTests(unittest.TestCase):
    def test_retry_after_header_wins(self):
        self.assertEqual(scan._retry_delay(0, {"Retry-After": "7"}), 7.0)

    def test_retry_after_is_capped(self):
        self.assertEqual(scan._retry_delay(0, {"Retry-After": "9999"}),
                         scan.MAX_BACKOFF_SECONDS)

    def test_rate_limit_reset_header_is_honoured(self):
        with patch("scan.time.time", return_value=1000.0):
            self.assertEqual(
                scan._retry_delay(0, {"X-RateLimit-Reset": "1005"}), 5.0
            )

    def test_exponential_backoff_grows_and_caps(self):
        self.assertEqual(scan._retry_delay(0), 1.0)
        self.assertEqual(scan._retry_delay(2), 4.0)
        self.assertEqual(scan._retry_delay(64), scan.MAX_BACKOFF_SECONDS)

    def test_malformed_headers_fall_back_to_backoff(self):
        self.assertEqual(scan._retry_delay(1, {"Retry-After": "soon"}), 2.0)


class PacingTests(unittest.TestCase):
    def tearDown(self):
        scan.REQUEST_INTERVAL_SECONDS = 0
        scan._last_request_at = 0.0

    def test_pacer_waits_between_requests(self):
        scan.REQUEST_INTERVAL_SECONDS = 1.0
        scan._last_request_at = 100.0
        with patch("scan.time.monotonic", side_effect=[100.2, 100.2]), \
             patch("scan.time.sleep") as sleep:
            scan._pace()
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 0.8)

    def test_pacer_does_not_wait_on_first_request(self):
        scan.REQUEST_INTERVAL_SECONDS = 1.0
        scan._last_request_at = 0.0
        with patch("scan.time.sleep") as sleep:
            scan._pace()
        sleep.assert_not_called()


class GraphQLRetryTests(unittest.TestCase):
    def test_retries_transient_http_error_then_succeeds(self):
        responses = [http_error(503), FakeResponse({"data": {"ok": True}})]
        with patch("urllib.request.urlopen", side_effect=responses), \
             patch("scan.time.sleep") as sleep:
            self.assertEqual(scan.graphql("token", "query", {}), {"ok": True})
        sleep.assert_called_once()

    def test_gives_up_after_max_attempts(self):
        responses = [http_error(502) for _ in range(scan.MAX_ATTEMPTS)]
        with patch("urllib.request.urlopen", side_effect=responses), \
             patch("scan.time.sleep") as sleep:
            with self.assertRaisesRegex(scan.GitHubAPIError, "HTTP 502"):
                scan.graphql("token", "query", {})
        self.assertEqual(sleep.call_count, scan.MAX_ATTEMPTS - 1)

    def test_retries_secondary_rate_limit_graphql_error(self):
        limited = {"errors": [{"type": "SECONDARY_RATE_LIMIT", "message": "slow down"}]}
        responses = [FakeResponse(limited), FakeResponse({"data": {"ok": True}})]
        with patch("urllib.request.urlopen", side_effect=responses), \
             patch("scan.time.sleep"):
            self.assertEqual(scan.graphql("token", "query", {}), {"ok": True})

    def test_retries_secondary_rate_limit_http_403(self):
        body = b'{"message": "You have exceeded a secondary rate limit."}'
        responses = [http_error(403, body), FakeResponse({"data": {"ok": True}})]
        with patch("urllib.request.urlopen", side_effect=responses), \
             patch("scan.time.sleep") as sleep:
            self.assertEqual(scan.graphql("token", "query", {}), {"ok": True})
        self.assertGreaterEqual(sleep.call_args.args[0], 30.0)

    def test_does_not_retry_permanent_graphql_error(self):
        denied = {"errors": [{"type": "NOT_FOUND", "message": "no such repo"}]}
        with patch("urllib.request.urlopen",
                   return_value=FakeResponse(denied)) as urlopen, \
             patch("scan.time.sleep") as sleep:
            with self.assertRaisesRegex(scan.GitHubAPIError, "NOT_FOUND|no such repo"):
                scan.graphql("token", "query", {})
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_does_not_retry_permanent_http_error(self):
        with patch("urllib.request.urlopen",
                   side_effect=http_error(401, b"Bad credentials")) as urlopen, \
             patch("scan.time.sleep") as sleep:
            with self.assertRaisesRegex(scan.GitHubAPIError, "HTTP 401"):
                scan.graphql("token", "query", {})
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()


class NestedConnectionPaginationTests(unittest.TestCase):
    @staticmethod
    def cross_reference(number, state="OPEN", merged=False, will_close=False):
        return {
            "willCloseTarget": will_close,
            "source": {
                "number": number,
                "url": f"https://github.com/acme/project/pull/{number}",
                "state": state,
                "mergedAt": "2026-02-01T00:00:00Z" if merged else None,
            },
        }

    def test_truncated_timeline_is_paginated(self):
        raw = raw_issue()
        raw["timelineItems"] = {
            "nodes": [self.cross_reference(1)],
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
        }
        payload = {"repository": {"issue": {"timelineItems": {
            "nodes": [self.cross_reference(2, merged=True, will_close=True)],
            "pageInfo": {"hasNextPage": False, "endCursor": "cursor-2"},
        }}}}
        with patch("scan.graphql", return_value=payload) as gql:
            scan._ensure_complete_metadata("token", raw, "acme/project")

        self.assertEqual(gql.call_count, 1)
        self.assertEqual(gql.call_args.args[2]["cursor"], "cursor-1")
        timeline = raw["timelineItems"]
        self.assertFalse(timeline["pageInfo"]["hasNextPage"])
        self.assertEqual([node["source"]["number"] for node in timeline["nodes"]], [1, 2])
        linked = scan.linked_pull_requests(raw)
        self.assertEqual({pr["number"] for pr in linked}, {1, 2})
        self.assertTrue(any(pr["merged"] and pr["will_close_target"] for pr in linked))

    def test_truncated_closing_references_are_paginated(self):
        raw = raw_issue()
        raw["closedByPullRequestsReferences"] = {
            "nodes": [{"number": 3, "url": "u3", "state": "MERGED",
                       "mergedAt": "2026-01-02T00:00:00Z"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-3"},
        }
        payload = {"repository": {"issue": {"closedByPullRequestsReferences": {
            "nodes": [{"number": 4, "url": "u4", "state": "OPEN", "mergedAt": None}],
            "pageInfo": {"hasNextPage": False, "endCursor": "cursor-4"},
        }}}}
        with patch("scan.graphql", return_value=payload):
            scan._ensure_complete_metadata("token", raw, "acme/project")

        connection = raw["closedByPullRequestsReferences"]
        self.assertEqual([node["number"] for node in connection["nodes"]], [3, 4])
        self.assertFalse(connection["pageInfo"]["hasNextPage"])

    def test_other_truncated_connections_still_fail(self):
        raw = raw_issue()
        raw["labels"] = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "x"}}
        with self.assertRaisesRegex(scan.GitHubAPIError, "more than 100 labels"):
            scan._ensure_complete_metadata("token", raw, "acme/project")

    def test_missing_cursor_fails_clearly(self):
        raw = raw_issue()
        raw["timelineItems"] = {"nodes": [], "pageInfo": {"hasNextPage": True}}
        with self.assertRaisesRegex(scan.GitHubAPIError, "without a cursor"):
            scan._ensure_complete_metadata("token", raw, "acme/project")


class ExistingIssueRefreshTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, tzinfo=timezone.utc)

    def test_refresh_batches_one_query_per_repository(self):
        existing = [{"repo": "acme/project", "number": number} for number in (1, 2, 3)]
        payload = {"repository": {f"issue_{n}": raw_issue(n) for n in (1, 2, 3)}}
        with patch("scan.graphql", return_value=payload) as gql:
            refreshed = scan.refresh_existing_issues("token", existing, self.now)
        self.assertEqual(gql.call_count, 1)
        self.assertIn("issue_1:", gql.call_args.args[1])
        self.assertEqual([item["number"] for item in refreshed], [1, 2, 3])

    def test_refresh_chunks_large_sets(self):
        total = scan.REFRESH_BATCH_SIZE + 1
        existing = [{"repo": "acme/project", "number": number} for number in range(1, total + 1)]
        payload = {"repository": {f"issue_{n}": raw_issue(n) for n in range(1, total + 1)}}
        with patch("scan.graphql", return_value=payload) as gql:
            refreshed = scan.refresh_existing_issues("token", existing, self.now)
        self.assertEqual(gql.call_count, 2)
        self.assertEqual(len(refreshed), total)

    def test_missing_issue_is_marked_not_found(self):
        payload = {"repository": {"issue_7": None}}
        with patch("scan.graphql", return_value=payload):
            refreshed = scan.refresh_existing_issues(
                "token", [{"repo": "acme/project", "number": 7}], self.now
            )
        self.assertEqual(refreshed[0]["state"], "not_found")
        self.assertTrue(refreshed[0]["missing_from_github"])

    def test_duplicate_entries_are_refreshed_once(self):
        existing = [{"repo": "acme/project", "number": 5},
                    {"repo": "acme/project", "number": 5}]
        payload = {"repository": {"issue_5": raw_issue(5)}}
        with patch("scan.graphql", return_value=payload):
            refreshed = scan.refresh_existing_issues("token", existing, self.now)
        self.assertEqual(len(refreshed), 1)

    def test_invalid_existing_entry_fails_clearly(self):
        with self.assertRaisesRegex(ValueError, "Invalid existing issue entry"):
            scan._group_existing_issues([{"repo": "missing-slash", "number": 1}])


if __name__ == "__main__":
    unittest.main()
