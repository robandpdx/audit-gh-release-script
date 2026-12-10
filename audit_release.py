#!/usr/bin/env python3
"""List pull requests associated with commits between two GitHub release tags."""

import argparse
import base64
import csv
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


API = "https://api.github.com"
FIELDS = [
    "pr_number", "pr_title", "merged_at", "html_url", "commit_sha",
    "commit_message", "source_branch", "target_branch",
]


class AuditError(Exception):
    pass


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(app_id, key_path):
    now = int(time.time())
    header = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode())
    message = f"{header}.{payload}"
    try:
        signature = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=message.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise AuditError("Could not sign the GitHub App JWT; check OpenSSL and the private key path.") from exc
    return f"{message}.{b64(signature)}"


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith(API + "/"):
            raise AuditError("Refusing to send credentials to a different API host.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GitHub:
    def __init__(self, max_wait):
        self.max_wait = max_wait
        self.opener = urllib.request.build_opener(SafeRedirect())
        self.app_id = os.environ.get("GITHUB_APP_ID")
        self.installation_id = os.environ.get("GITHUB_APP_INSTALLATION_ID")
        self.key_path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH")
        self.app_enabled = all((self.app_id, self.installation_id, self.key_path))
        self.token = None
        self.expires = 0
        if not self.app_enabled:
            self.token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            if not self.token:
                try:
                    self.token = subprocess.run(
                        ["gh", "auth", "token"], text=True, capture_output=True, check=True,
                    ).stdout.strip()
                except (OSError, subprocess.CalledProcessError) as exc:
                    raise AuditError("Set GitHub App credentials or a PAT (GH_TOKEN/GITHUB_TOKEN), or log in with gh.") from exc
            if not self.token:
                raise AuditError("No GitHub authentication token is available.")

    def get_token(self):
        if self.app_enabled and time.time() >= self.expires - 60:
            jwt = app_jwt(self.app_id, self.key_path)
            installation = urllib.parse.quote(self.installation_id, safe="")
            data, _ = self.request(
                f"{API}/app/installations/{installation}/access_tokens",
                token=jwt, method="POST",
            )
            self.token = data["token"]
            self.expires = datetime.datetime.fromisoformat(
                data["expires_at"].replace("Z", "+00:00")
            ).timestamp()
        return self.token

    def request(self, url, token=None, method="GET"):
        if not url.startswith(API + "/"):
            raise AuditError("Refusing to send credentials to a different API host.")
        for attempt in range(6):
            auth = token if token is not None else self.get_token()
            request = urllib.request.Request(
                url, method=method, headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": "Bearer " + auth,
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "audit-gh-release-script",
                },
            )
            try:
                with self.opener.open(request, timeout=60) as response:
                    return json.load(response), response.headers
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                try:
                    message = json.loads(body).get("message", "")
                except (ValueError, AttributeError):
                    message = ""
                limited = exc.code == 429 or (
                    exc.code == 403 and (
                        exc.headers.get("X-RateLimit-Remaining") == "0"
                        or exc.headers.get("Retry-After") is not None
                        or "rate limit" in message.lower()
                    )
                )
                if not limited or attempt == 5:
                    raise AuditError(f"GitHub API request failed (HTTP {exc.code}): {message or exc.reason}") from exc
                retry_after = exc.headers.get("Retry-After")
                reset = exc.headers.get("X-RateLimit-Reset")
                try:
                    if retry_after is not None:
                        delay = max(0, int(retry_after))
                    elif exc.headers.get("X-RateLimit-Remaining") == "0" and reset:
                        delay = max(0, int(reset) - int(time.time()) + 1)
                    else:
                        delay = 60 * (2 ** attempt)
                except ValueError:
                    delay = 60 * (2 ** attempt)
                if delay > self.max_wait:
                    raise AuditError(f"Rate limit requires waiting {delay}s, above --max-wait ({self.max_wait}s).") from exc
                print(f"GitHub rate limit reached; retrying in {delay}s.", file=sys.stderr)
                time.sleep(delay)
            except urllib.error.URLError as exc:
                raise AuditError(f"GitHub API connection failed: {exc.reason}") from exc

    def pages(self, url):
        while url:
            data, headers = self.request(url)
            yield data
            url = None
            for link in headers.get("Link", "").split(","):
                parts = link.split(";")
                if any(part.strip() == 'rel="next"' for part in parts[1:]):
                    url = parts[0].strip().strip("<>")
                    break


def audit(client, repo, previous_tag, new_tag, branch, all_commits):
    owner, name = repo.split("/")
    repo_path = f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"
    root = f"{API}/repos/{repo_path}"
    if not branch:
        branch = client.request(root)[0]["default_branch"]
    previous = urllib.parse.quote(previous_tag, safe="")
    new = urllib.parse.quote(new_tag, safe="")
    compare_url = f"{root}/compare/{previous}...{new}?per_page=100"
    seen = set()
    for page in client.pages(compare_url):
        for commit in page["commits"]:
            if not all_commits and len(commit["parents"]) <= 1:
                continue
            sha = commit["sha"]
            url = f"{root}/commits/{urllib.parse.quote(sha, safe='')}/pulls?per_page=100"
            for pulls in client.pages(url):
                for pr in pulls:
                    if not pr["merged_at"] or pr["base"]["ref"] != branch or pr["number"] in seen:
                        continue
                    seen.add(pr["number"])
                    yield {
                        "pr_number": pr["number"],
                        "pr_title": pr["title"],
                        "merged_at": pr["merged_at"],
                        "html_url": pr["html_url"],
                        "commit_sha": sha,
                        "commit_message": next(iter(commit["commit"]["message"].splitlines()), ""),
                        "source_branch": pr["head"]["ref"],
                        "target_branch": pr["base"]["ref"],
                    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous_tag", help="previous release tag")
    parser.add_argument("new_tag", help="new release tag")
    parser.add_argument("--repo", required=True, metavar="OWNER/REPO", help="GitHub repository")
    parser.add_argument("--branch", help="release branch (defaults to the repository's default branch)")
    parser.add_argument("--all-commits", action="store_true", help="include non-merge commits")
    parser.add_argument("--max-wait", type=int, default=3600, metavar="SECONDS",
                        help="maximum wait for each rate-limit retry (default: 3600)")
    args = parser.parse_args(argv)
    if len(args.repo.split("/")) != 2 or not all(args.repo.split("/")):
        parser.error("--repo must be OWNER/REPO")
    if args.max_wait < 0:
        parser.error("--max-wait must be non-negative")
    try:
        client = GitHub(args.max_wait)
        writer = csv.DictWriter(sys.stdout, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(audit(client, args.repo, args.previous_tag, args.new_tag, args.branch, args.all_commits))
    except (AuditError, KeyError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
