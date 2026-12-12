import io
import json
import traceback
import unittest
from contextlib import redirect_stdout
from datetime import date
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from util import zepp_helper


FAKE_TOKEN = "mock-token-that-must-not-appear-in-diagnostics"


def make_response(status_code=200, body=None, headers=None):
    response = Mock(status_code=status_code, headers=headers or {})
    response.json.return_value = body
    return response


class ZeppHelperTests(unittest.TestCase):
    def setUp(self):
        request_patch = patch.object(zepp_helper.requests, "request")
        self.request = request_patch.start()
        self.addCleanup(request_patch.stop)

    def test_definitive_app_token_rejection_returns_false_without_response_data(self):
        self.request.return_value = make_response(401, {"message": FAKE_TOKEN})

        accepted, message = zepp_helper.check_app_token(FAKE_TOKEN, 123)

        self.assertFalse(accepted)
        self.assertNotIn(FAKE_TOKEN, message)
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.kwargs["params"]["userid"], 123)

    def test_explicit_login_token_rejection_keeps_grant_app_token_return_shape(self):
        self.request.return_value = make_response(
            body={"result": "error", "error_code": "invalid_token", "detail": FAKE_TOKEN}
        )

        token, message = zepp_helper.grant_app_token(FAKE_TOKEN)

        self.assertIsNone(token)
        self.assertNotIn(FAKE_TOKEN, message)

    def test_successful_app_token_grant_does_not_log_token(self):
        self.request.return_value = make_response(
            body={"result": "ok", "token_info": {"app_token": FAKE_TOKEN}}
        )

        output = io.StringIO()
        with redirect_stdout(output):
            result = zepp_helper.grant_app_token("mock-login-token")

        self.assertEqual(result, (FAKE_TOKEN, None))
        self.assertNotIn(FAKE_TOKEN, output.getvalue())

    def test_refresh_query_preserves_login_token_and_other_parameters(self):
        self.request.return_value = make_response(
            body={"result": "ok", "token_info": {"app_token": FAKE_TOKEN}}
        )
        login_token = "mock+a%2B/=b&extra"

        self.assertEqual(zepp_helper.grant_app_token(login_token), (FAKE_TOKEN, None))

        method, url = self.request.call_args.args
        prepared = requests.Request(method, url, params=self.request.call_args.kwargs["params"]).prepare()
        self.assertEqual(
            parse_qs(urlsplit(prepared.url).query),
            {
                "app_name": ["com.xiaomi.hm.health"],
                "dn": ["api-user.huami.com,api-mifit.huami.com,app-analytics.huami.com"],
                "login_token": [login_token],
            },
        )

    def test_login_redirect_decodes_once_and_preserves_literal_plus(self):
        examples = (
            ("?access=mock+a&refresh=unused", "mock+a"),
            ("?access=mock%2Ba%252B%26b%3D%2F", "mock+a%2B&b=/"),
            ("#access=mock%2Ba", "mock+a"),
        )
        for redirect, expected in examples:
            with self.subTest(redirect=redirect):
                self.request.return_value = make_response(
                    303, headers={"Location": f"https://example.invalid/callback{redirect}"}
                )

                access_token, message = zepp_helper.login_access_token("test@example.invalid", "mock-password")
                self.assertEqual((access_token, message), (expected, None))

                self.request.return_value = make_response(body={
                    "result": "ok", "token_info": {"login_token": FAKE_TOKEN, "app_token": FAKE_TOKEN, "user_id": 123}
                })
                zepp_helper.grant_login_tokens(access_token, "mock-device")
                method, url = self.request.call_args.args
                prepared = requests.Request(method, url, data=self.request.call_args.kwargs["data"]).prepare()
                self.assertEqual(parse_qs(prepared.body)["code"], [expected])

    def test_exhausted_app_token_probe_raises_temporary_error(self):
        self.request.return_value = make_response(503, {"message": FAKE_TOKEN})

        with patch.object(zepp_helper.time, "sleep"):
            with self.assertRaises(zepp_helper.TemporaryServiceError) as error:
                zepp_helper.check_app_token(FAKE_TOKEN, 123)

        self.assertEqual(self.request.call_count, 3)
        self.assertNotIn(FAKE_TOKEN, str(error.exception))

    def test_unexpected_auth_response_does_not_indicate_invalid_credentials(self):
        with self.subTest("non-JSON token probe"):
            response = make_response()
            response.json.side_effect = ValueError(FAKE_TOKEN)
            self.request.return_value = response
            with self.assertRaises(zepp_helper.TemporaryServiceError) as error:
                zepp_helper.check_app_token(FAKE_TOKEN, 123)
            self.assertNotIn(FAKE_TOKEN, "".join(traceback.format_exception(error.exception)))

        with self.subTest("incomplete token grant"):
            self.request.return_value = make_response(
                body={"result": "ok", "token_info": {"login_token": FAKE_TOKEN}}
            )
            with self.assertRaises(zepp_helper.TemporaryServiceError):
                zepp_helper.grant_login_tokens("mock-access-token", "mock-device")

        with self.subTest("login redirect missing Location"):
            self.request.return_value = make_response(303)
            with self.assertRaises(zepp_helper.TemporaryServiceError):
                zepp_helper.login_access_token("test@example.invalid", "mock-password")

    def test_auth_network_error_does_not_expose_request_details(self):
        self.request.side_effect = requests.Timeout(FAKE_TOKEN)

        with patch.object(zepp_helper.time, "sleep"):
            with self.assertRaises(zepp_helper.TemporaryServiceError) as error:
                zepp_helper.grant_app_token(FAKE_TOKEN)

        self.assertEqual(self.request.call_count, 3)
        self.assertNotIn(FAKE_TOKEN, "".join(traceback.format_exception(error.exception)))

    def test_step_submission_uses_target_date_and_configured_count(self):
        self.request.return_value = make_response(body={"message": "success"})
        target_date = date(2024, 2, 29)

        result = zepp_helper.post_fake_brand_data("12345", FAKE_TOKEN, "mock-user", target_date)

        self.assertEqual(result, (True, "success"))
        self.request.assert_called_once()
        request = self.request.call_args
        form = parse_qs(request.kwargs["data"])
        records = json.loads(form["data_json"][0])
        self.assertEqual(request.args[0].lower(), "post")
        self.assertIs(request.kwargs["allow_redirects"], False)
        self.assertEqual(request.kwargs["headers"]["apptoken"], FAKE_TOKEN)
        self.assertEqual(form["userid"], ["mock-user"])
        self.assertEqual(records[0]["date"], target_date.isoformat())
        self.assertEqual(json.loads(records[0]["summary"])["stp"]["ttl"], 12345)

    def test_ambiguous_step_submission_is_not_replayed(self):
        self.request.side_effect = requests.Timeout(FAKE_TOKEN)

        with patch.object(zepp_helper.time, "sleep"):
            success, message = zepp_helper.post_fake_brand_data(
                "12345", FAKE_TOKEN, "mock-user", date(2024, 2, 29)
            )

        self.assertFalse(success)
        self.assertNotIn(FAKE_TOKEN, message)
        self.request.assert_called_once()
