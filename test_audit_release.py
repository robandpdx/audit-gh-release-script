import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import audit_release as audit


def commit(sha, parents, message):
    return {"sha": sha, "parents": [{}] * parents, "commit": {"message": message}}


def pull(number, branch="main", merged=True):
    return {
        "number": number, "title": f"PR {number}", "merged_at": "2026-01-01T00:00:00Z" if merged else None,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "head": {"ref": "feature"}, "base": {"ref": branch},
    }


class FakeClient:
    def __init__(self):
        self.urls = []

    def request(self, url):
        return {"default_branch": "main"}, {}

    def pages(self, url):
        self.urls.append(url)
        if "/compare/" in url:
            yield {"commits": [commit("merge", 2, "Merge\nbody"), commit("single", 1, "single")]}
            yield {"commits": [commit("merge2", 2, "")]}
        elif "/merge/pulls" in url:
            yield [pull(1), pull(2, "other")]
            yield [pull(3, merged=False)]
        elif "/single/pulls" in url:
            yield [pull(4), pull(1)]
        else:
            yield [pull(1), pull(5)]


class AuditTests(unittest.TestCase):
    def test_merge_commits_default_and_deduplication(self):
        client = FakeClient()
        rows = list(audit.audit(client, "o/r", "v1", "v2", None, False))
        self.assertEqual([row["pr_number"] for row in rows], [1, 5])
        self.assertEqual([row["commit_message"] for row in rows], ["Merge", ""])
        self.assertEqual(rows[0]["commit_sha"], "merge")
        self.assertEqual(rows[0]["source_branch"], "feature")
        self.assertEqual(rows[0]["target_branch"], "main")
        self.assertFalse(any("/single/pulls" in url for url in client.urls))

    def test_all_commits_and_branch_override(self):
        client = FakeClient()
        rows = list(audit.audit(client, "o/r", "release/1", "release/2", "main", True))
        self.assertEqual([row["pr_number"] for row in rows], [1, 4, 5])
        self.assertEqual(rows[1]["commit_message"], "single")
        self.assertIn("release%2F1...release%2F2", client.urls[0])
        rows = list(audit.audit(FakeClient(), "o/r", "v1", "v2", "other", False))
        self.assertEqual([row["pr_number"] for row in rows], [2])


class Response:
    def __init__(self, value, headers=None):
        self.body = io.BytesIO(json.dumps(value).encode())
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.body.close()

    def read(self, *args):
        return self.body.read(*args)


class GitHubTests(unittest.TestCase):
    def client(self):
        with patch.dict("os.environ", {"GH_TOKEN": "test-token"}, clear=True):
            return audit.GitHub(100)

    def test_pagination_and_bearer_authentication(self):
        client = self.client()
        urls = []

        def open_request(request, timeout):
            urls.append(request.full_url)
            self.assertEqual(request.get_header("Authorization"), "Bearer " + client.token)
            return Response([len(urls)], {"Link": f'<{audit.API}/next>; rel="next"'} if len(urls) == 1 else {})

        with patch.object(client.opener, "open", side_effect=open_request):
            self.assertEqual(list(client.pages(f"{audit.API}/first")), [[1], [2]])
        self.assertEqual(urls, [f"{audit.API}/first", f"{audit.API}/next"])

    def test_rate_limit_retry_and_wait_cap(self):
        client = self.client()
        error = urllib.error.HTTPError(
            audit.API, 429, "limited", {"Retry-After": "2"}, io.BytesIO(b'{"message":"rate limit"}')
        )
        with patch.object(client.opener, "open", side_effect=[error, Response({"ok": True})]), \
                patch("time.sleep") as sleep:
            self.assertEqual(client.request(f"{audit.API}/test")[0], {"ok": True})
            sleep.assert_called_once_with(2)
        error = urllib.error.HTTPError(
            audit.API, 403, "limited", {"Retry-After": "101"}, io.BytesIO(b'{"message":"rate limit"}')
        )
        with patch.object(client.opener, "open", side_effect=error), patch("time.sleep") as sleep:
            with self.assertRaisesRegex(audit.AuditError, "above --max-wait"):
                client.request(f"{audit.API}/test")
            sleep.assert_not_called()

    def test_app_preferred_and_token_refreshed(self):
        env = {
            "GITHUB_APP_ID": "1", "GITHUB_APP_INSTALLATION_ID": "2",
            "GITHUB_APP_PRIVATE_KEY_PATH": "/key", "GH_TOKEN": "pat",
        }
        with patch.dict("os.environ", env, clear=True):
            client = audit.GitHub(100)
        with patch.object(audit, "app_jwt", return_value="jwt"), \
                patch.object(client, "request", return_value=(
                    {"token": "installation", "expires_at": "2099-01-01T00:00:00Z"}, {}
                )) as request:
            self.assertEqual(client.get_token(), "installation")
            self.assertEqual(client.get_token(), "installation")
            request.assert_called_once_with(
                f"{audit.API}/app/installations/2/access_tokens", token="jwt", method="POST"
            )

    def test_rejects_external_pagination_url(self):
        client = self.client()
        with self.assertRaisesRegex(audit.AuditError, "different API host"):
            client.request("https://example.com/steal")


if __name__ == "__main__":
    unittest.main()
