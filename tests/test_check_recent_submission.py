import contextlib
import io
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tools import check_recent_submission as monitor


NOW = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
REPO = "owner/example"
REPO_PATH = f"/repos/{REPO}"
RUNS_PATH = f"{REPO_PATH}/actions/workflows/run.yml/runs"
JOBS_PATH = f"{REPO_PATH}/actions/runs/7/jobs"


def collection(key, *items):
    return {"total_count": len(items), key: list(items)}


def workflow_run(run_id=7, branch="release/stable", updated_at="2026-12-10T10:00:00Z", event="schedule"):
    return {
        "id": run_id,
        "head_branch": branch,
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": updated_at,
        "event": event,
        "status": "completed",
        "conclusion": "failure",
    }


def workflow_step(completed_at, status="completed", conclusion="success", name=monitor.SUBMISSION_STEP):
    return {"name": name, "status": status, "conclusion": conclusion, "completed_at": completed_at}


class SubmissionCheckTests(unittest.TestCase):
    def client(self, runs, jobs):
        client = monitor.GitHubClient(None)
        api = {
            REPO_PATH: {"default_branch": "release/stable"},
            RUNS_PATH: collection("workflow_runs", *runs),
            JOBS_PATH: collection("jobs", *jobs),
        }
        client.get = Mock(side_effect=lambda url: api[urlsplit(url).path])
        return client

    def test_marker_at_cutoff_counts_even_when_run_failed(self):
        client = self.client(
            [workflow_run(5, branch="test"), workflow_run(6, updated_at="2026-12-09T09:59:59Z"), workflow_run()],
            [{"status": "completed", "conclusion": "failure", "steps": [workflow_step("2026-12-09T18:00:00+08:00")]}],
        )

        self.assertEqual(
            monitor.find_submission(client, REPO, 24, NOW),
            (7, datetime(2026, 12, 9, 10, tzinfo=timezone.utc)),
        )
        requests = [call.args[0] for call in client.get.call_args_list]
        run_query = parse_qs(urlsplit(requests[1]).query)
        self.assertEqual(run_query["branch"], ["release/stable"])
        self.assertEqual(run_query["created"], ["2026-10-05T10:00:00Z..2026-12-10T10:00:00Z"])
        self.assertEqual(parse_qs(urlsplit(requests[2]).query)["filter"], ["all"])
        self.assertEqual(len(requests), 3)

    def test_skipped_old_future_and_unrelated_steps_do_not_count(self):
        client = self.client(
            [workflow_run()],
            [{"steps": [
                workflow_step("2026-12-09T09:59:59Z"),
                workflow_step("2026-12-10T10:00:01Z"),
                workflow_step(None, conclusion="skipped"),
                workflow_step("2026-12-10T09:59:59Z", name="Run MiMotion"),
            ]}],
        )
        self.assertIsNone(monitor.find_submission(client, REPO, 24, NOW))

    def test_manual_success_counts_by_default_but_not_in_scheduled_only_mode(self):
        client = self.client(
            [workflow_run(event="workflow_dispatch")],
            [{"steps": [workflow_step("2026-12-10T09:00:00Z")]}],
        )
        self.assertEqual(monitor.find_submission(client, REPO, 24, NOW)[0], 7)
        default_query = parse_qs(urlsplit(client.get.call_args_list[1].args[0]).query)
        self.assertNotIn("event", default_query)

        client.get.reset_mock()
        self.assertIsNone(monitor.find_submission(client, REPO, 24, NOW, scheduled_only=True))
        scheduled_query = parse_qs(urlsplit(client.get.call_args_list[1].args[0]).query)
        self.assertEqual(scheduled_query["event"], ["schedule"])
        self.assertEqual(client.get.call_count, 2)

    def test_scheduled_only_finds_scheduled_marker_after_ignoring_manual_run(self):
        client = self.client(
            [workflow_run(6, event="workflow_dispatch"), workflow_run()],
            [{"steps": [workflow_step("2026-12-10T09:00:00Z")]}],
        )
        self.assertEqual(monitor.find_submission(client, REPO, 24, NOW, scheduled_only=True)[0], 7)
        self.assertEqual(client.get.call_count, 3)

    def test_job_pagination_finds_a_marker_on_the_next_page(self):
        client = self.client([workflow_run()], [])
        get = client.get.side_effect

        def paginated_response(url):
            parts = urlsplit(url)
            if parts.path != JOBS_PATH:
                return get(url)
            page = parse_qs(parts.query)["page"]
            steps = [workflow_step("2026-12-10T09:00:00Z")] if page == ["2"] else []
            return {"total_count": 2, "jobs": [{"steps": steps}]}

        client.get.side_effect = paginated_response
        self.assertEqual(monitor.find_submission(client, REPO, 24, NOW)[0], 7)
        self.assertEqual(client.get.call_count, 4)

    def test_pagination_limit_is_a_lookup_error(self):
        client = monitor.GitHubClient(None)
        client.get = Mock(return_value={"total_count": 3, "jobs": [{"steps": []}]})
        with patch.object(monitor, "MAX_PAGES", 2):
            with self.assertRaises(monitor.GitHubLookupError):
                list(client.list_items(JOBS_PATH, "jobs"))
        self.assertEqual(client.get.call_count, 2)

    def test_cli_exit_codes_distinguish_healthy_stale_and_lookup_error(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with patch.object(
                monitor, "find_submission", side_effect=[(7, NOW), None, monitor.GitHubLookupError("API error")]
            ) as find:
                self.assertEqual(monitor.main([REPO, "--hours", "24"]), 0)
                self.assertEqual(monitor.main([REPO, "--scheduled-only"]), 1)
                self.assertEqual(monitor.main([REPO]), 3)
        self.assertEqual([call.kwargs["scheduled_only"] for call in find.call_args_list], [False, True, False])

    def test_cli_rejects_invalid_arguments_before_http(self):
        with patch.object(monitor, "GitHubClient") as client, contextlib.redirect_stderr(io.StringIO()):
            for args in [["https://github.com/owner/example"], ["owner/.."], [REPO, "--hours", "0"], [REPO, "--hours", "169"]]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                    monitor.main(args)
                self.assertEqual(error.exception.code, 2)
            client.assert_not_called()

    def test_token_is_sent_to_github_and_never_printed_on_api_error(self):
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": "private-token"}, clear=True),
            patch.object(monitor.http.client, "HTTPSConnection") as connection,
            contextlib.redirect_stderr(stderr),
        ):
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 403
            self.assertEqual(monitor.main([REPO]), 3)
        self.assertEqual(connection.call_args.args[0], "api.github.com")
        request = connection.return_value.request.call_args
        self.assertEqual(request.args, ("GET", REPO_PATH))
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer private-token")
        self.assertIn("HTTP 403", stderr.getvalue())
        self.assertNotIn("private-token", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
