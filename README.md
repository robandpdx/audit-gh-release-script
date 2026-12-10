# Audit GitHub releases

List pull requests associated with commits between two release tags. The script
uses the GitHub REST API and emits CSV to standard output, including PR number,
title, merge time, URL, commit SHA, the first line of the commit message, and
source and target branch. Diagnostics go to standard error.

## Requirements and authentication

Use Python 3 and, for GitHub App authentication, OpenSSL. Install the app on
the repository with **Contents: read** and **Pull requests: read** permissions.
Set all three variables to use the app installation (this takes precedence over
any PAT):

```sh
export GITHUB_APP_ID=12345
export GITHUB_APP_INSTALLATION_ID=67890
export GITHUB_APP_PRIVATE_KEY_PATH=/secure/path/private-key.pem
```

Keep the private key outside the repository. The script creates an installation
token and refreshes it when needed. If any app credential is missing, it uses
`GH_TOKEN`, then `GITHUB_TOKEN`, then `gh auth token` (if the GitHub CLI is
installed and logged in). A fine-grained PAT needs access to the repository and
the same read permissions; a classic PAT needs `repo` for private repositories.
Errors using configured app credentials are reported rather than silently
switching identities.

## Usage

```sh
python3 audit_release.py v1.2.0 v1.3.0 --repo OWNER/REPO > release-prs.csv
python3 audit_release.py v1.2.0 v1.3.0 --repo OWNER/REPO --branch release/1.x --all-commits > release-prs.csv
```

The comparison includes commits reachable from the new tag but not the previous
tag. By default, only commits with more than one parent are queried. Use
`--all-commits` to include single-parent commits, including squash and rebase
merges. Only PRs with a merge time whose target branch matches `--branch` are
included; that option defaults to the repository's current default branch. Tags
do not identify a release branch, so specify `--branch` for a release made from
another branch. Duplicate PRs appear once, with the first associated commit
encountered. A PR can be associated with more than one commit; the reported SHA
is that associated commit, not necessarily the PR's merge commit.

The output is CSV with a header. Fields containing commas, quotes, or newlines
are CSV-quoted. A failure exits nonzero and may leave partial CSV output; check
the exit status before using the file.

## Pagination and rate limits

The script follows GitHub's pagination links for both the comparison and each
commit's associated PRs. It makes approximately one request per selected commit,
plus comparison pages, PR pagination, and authentication/repository requests.
Thus, roughly 5,000 selected commits can exhaust a fresh 5,000-request hourly
budget, and fewer can exhaust an already-used budget or trigger secondary
limits. Merge-only mode generally uses fewer requests than `--all-commits`.

A PAT generally shares a 5,000 requests/hour user budget with other requests
made on that user's behalf. A GitHub App installation generally has a separate
minimum 5,000 requests/hour budget, which can scale up to 12,500 for larger
installations; GitHub Enterprise Cloud installations have a 15,000/hour limit.
These are examples, not guarantees: other activity and secondary rate limits
also count. See [GitHub's rate-limit documentation](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api).

On a rate-limit response, the script waits for `Retry-After` or the primary
limit reset, or uses exponential backoff for secondary limits. It retries up to
five times and refuses any individual wait longer than one hour by default.
Set `--max-wait SECONDS` to change this limit (use `0` to avoid waiting).

## Tests

```sh
python3 -m unittest -v test_audit_release
```