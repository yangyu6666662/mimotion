"""Look for a recent successful MiMotion submission in GitHub Actions."""

import argparse
import http.client
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode


SUBMISSION_STEP = "Record successful step submission"
API_HOST = "api.github.com"
PAGE_SIZE = 100
MAX_PAGES = 10
MAX_REQUESTS = 50
LOOKUP_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10
MAX_HOURS = 168
# A run can be rerun for 30 days and a workflow can take up to 35 days.
RUN_LOOKBACK = timedelta(days=65)
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}")


class GitHubLookupError(Exception):
    """The lookup could not establish the submission status."""


class GitHubClient:
    def __init__(self, token: str | None):
        self.headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "mimotion-submission-check",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.requests_made = 0
        self.deadline = time.monotonic() + LOOKUP_TIMEOUT_SECONDS

    def get(self, path: str) -> dict:
        remaining = self.deadline - time.monotonic()
        if self.requests_made >= MAX_REQUESTS or remaining <= 0:
            raise GitHubLookupError("GitHub lookup exceeded its request or time budget.")
        self.requests_made += 1

        connection = http.client.HTTPSConnection(API_HOST, timeout=min(REQUEST_TIMEOUT_SECONDS, remaining))
        try:
            connection.request("GET", path, headers=self.headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise GitHubLookupError(f"GitHub API returned HTTP {response.status}.")
                payload = json.load(response)
        except (OSError, http.client.HTTPException, ValueError):
            raise GitHubLookupError("GitHub API request or response failed.") from None
        finally:
            connection.close()

        if not isinstance(payload, dict):
            raise GitHubLookupError("GitHub API returned an invalid response.")
        return payload

    def list_items(self, path: str, key: str, **filters):
        seen = 0
        for page in range(1, MAX_PAGES + 1):
            query = urlencode({**filters, "per_page": PAGE_SIZE, "page": page})
            payload = self.get(f"{path}?{query}")
            entries = payload.get(key)
            total = payload.get("total_count")
            if not isinstance(entries, list) or type(total) is not int or total < 0:
                raise GitHubLookupError("GitHub API returned invalid pagination data.")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise GitHubLookupError("GitHub API returned an invalid list entry.")
                yield entry
            seen += len(entries)
            if seen >= total:
                return
            if not entries:
                break
        raise GitHubLookupError("GitHub API pagination ended before all matching records were checked.")


def parse_timestamp(value) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise GitHubLookupError("GitHub API returned an invalid timestamp.") from None
    if timestamp.tzinfo is None:
        raise GitHubLookupError("GitHub API returned a timestamp without a time zone.")
    return timestamp


def find_submission(
    client: GitHubClient, repo: str, hours: int, now: datetime, *, scheduled_only: bool = False
) -> tuple[int, datetime] | None:
    repo_path = f"/repos/{repo}"
    default_branch = client.get(repo_path).get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise GitHubLookupError("GitHub API did not identify the default branch.")

    cutoff = now - timedelta(hours=hours)
    oldest_run = (cutoff - RUN_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    newest_run = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    event_filter = {"event": "schedule"} if scheduled_only else {}
    runs = client.list_items(
        f"{repo_path}/actions/workflows/run.yml/runs",
        "workflow_runs",
        branch=default_branch,
        created=f"{oldest_run}..{newest_run}",
        **event_filter,
    )
    for run in runs:
        if run.get("head_branch") != default_branch:
            continue
        if scheduled_only and run.get("event") != "schedule":
            continue
        if run.get("status") == "completed" and parse_timestamp(run.get("updated_at")) < cutoff:
            continue

        run_id = run.get("id")
        if type(run_id) is not int or run_id <= 0:
            raise GitHubLookupError("GitHub API returned an invalid run ID.")
        for job in client.list_items(f"{repo_path}/actions/runs/{run_id}/jobs", "jobs", filter="all"):
            steps = job.get("steps")
            if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
                raise GitHubLookupError("GitHub API returned invalid workflow steps.")
            for step in steps:
                if (
                    step.get("name") == SUBMISSION_STEP
                    and step.get("status") == "completed"
                    and step.get("conclusion") == "success"
                ):
                    submitted_at = parse_timestamp(step.get("completed_at"))
                    if cutoff <= submitted_at <= now:
                        return run_id, submitted_at
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="owner/repo", help="GitHub repository to check.")
    parser.add_argument("--hours", type=int, default=24, help=f"Look back 1 to {MAX_HOURS} hours (default 24).")
    parser.add_argument("--scheduled-only", action="store_true", help="Count only scheduled workflow runs.")
    args = parser.parse_args(argv)
    if not REPOSITORY_NAME.fullmatch(args.repo) or args.repo.split("/")[1] in {".", ".."}:
        parser.error("repo must be in owner/repo format.")
    if not 1 <= args.hours <= MAX_HOURS:
        parser.error(f"--hours must be from 1 to {MAX_HOURS}.")

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    try:
        match = find_submission(
            GitHubClient(token), args.repo, args.hours, datetime.now(timezone.utc), scheduled_only=args.scheduled_only
        )
    except GitHubLookupError as error:
        print(f"Lookup failed: {error}", file=sys.stderr)
        return 3

    scope = "scheduled MiMotion" if args.scheduled_only else "MiMotion"
    if match is None:
        print(f"Stale: no successful {scope} submission in the last {args.hours} hour(s).")
        return 1

    run_id, submitted_at = match
    print(f"Healthy: {scope} submission recorded at {submitted_at.astimezone(timezone.utc).isoformat()} (run {run_id}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
