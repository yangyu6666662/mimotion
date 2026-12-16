import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytz

import main
from util.aes_help import TOKEN_CACHE_HEADER, decrypt_token_cache, encrypt_data


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enter_patch(tempfile.TemporaryDirectory())
        self.root = Path(temp_dir)
        self.cache = self.root / "encrypted_tokens.data"
        self.summary = self.root / "summary"
        self.output = self.root / "output"
        self.key = b"0123456789abcdef"
        self.account = "alice@example.test"
        self.config = {"USER": self.account, "PWD": "test-password", "SLEEP_GAP": 0}
        self.stored_tokens = {
            self.account: {
                "device_id": "test-device",
                "user_id": 123,
                "app_token": "test-app-token",
                "login_token": "test-login-token",
                "access_token": "test-access-token",
            }
        }
        self.enter_patch(patch.object(main, "TOKEN_DATA_PATH", self.cache))
        self.env = self.enter_patch(patch.dict(os.environ, {
            "AES_KEY": self.key.decode(),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(self.summary),
        }, clear=True))
        self.logs = self.enter_patch(redirect_stdout(io.StringIO()))

    def enter_patch(self, context):
        value = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return value

    def init_at(self, utc_time):
        self.env["CONFIG"] = json.dumps(self.config)
        beijing_time = pytz.utc.localize(utc_time).astimezone(pytz.timezone("Asia/Shanghai"))
        with patch.object(main, "get_beijing_time", return_value=beijing_time):
            main.init_runtime()
        return beijing_time.date()

    def write_legacy_cache(self):
        legacy = encrypt_data(json.dumps(self.stored_tokens).encode(), self.key)
        self.cache.write_bytes(legacy)
        return legacy

    def test_submission_uses_beijing_date_and_keeps_unchanged_legacy_cache(self):
        legacy = self.write_legacy_cache()
        target_date = self.init_at(datetime(2026, 12, 9, 23, 30))
        with (
            patch.object(main.zeppHelper, "check_app_token", return_value=(True, None)),
            patch.object(main.zeppHelper, "post_fake_brand_data", return_value=(True, "success")) as post,
        ):
            result = main.execute()

        self.assertEqual(result, 0)
        self.assertEqual(target_date.isoformat(), "2026-12-10")
        self.assertEqual(post.call_args.args[-1], target_date)
        self.assertEqual(self.cache.read_bytes(), legacy)
        self.assertEqual(self.output.read_text(), "submitted_count=1\n")
        self.assertIn("正式运行", self.summary.read_text(encoding="utf-8"))

    def test_repository_step_floor_applies_to_morning_submission(self):
        self.write_legacy_cache()
        self.env.update(
            ZEPP_USER=self.account,
            ZEPP_PASSWORD="test-password",
            MIN_STEP="9000",
            MAX_STEP="33000",
            MIN_SUBMISSION_STEP="8001",
        )
        start_time = pytz.timezone("Asia/Shanghai").localize(datetime(2026, 12, 16, 9, 25))
        with (
            patch.object(main, "get_beijing_time", return_value=start_time),
            patch.object(main.zeppHelper, "check_app_token", return_value=(True, None)),
            patch.object(main.zeppHelper, "post_fake_brand_data", return_value=(True, "success")) as post,
            patch.object(main.random, "randint", side_effect=lambda lower, upper: lower) as pick_step,
        ):
            main.init_runtime()
            self.assertEqual(main.execute(), 0)

        pick_step.assert_called_once_with(8001, 14125)
        self.assertEqual(post.call_args.args[0], "8001")

    def test_step_floor_provides_valid_range_just_after_midnight(self):
        self.config.update(MIN_STEP=9000, MAX_STEP=33000, MIN_SUBMISSION_STEP=8001)
        self.init_at(datetime(2026, 12, 16, 16, 0))
        self.assertEqual((main.min_step, main.max_step), (8001, 8001))

    def test_step_plan_rejects_an_impossible_submission_floor(self):
        cases = [
            ({"STEP_MODE": "random", "MAX_STEP": 8000, "MIN_STEP": 0}, "MAX_STEP"),
            ({"STEP_MODE": "fixed", "FIXED_STEP": 8000}, "FIXED_STEP"),
        ]
        for options, label in cases:
            with self.subTest(mode=options["STEP_MODE"]):
                with self.assertRaisesRegex(main.ConfigError, label):
                    main.resolve_step_plan({**options, "MIN_SUBMISSION_STEP": 8001})

    def test_transient_token_check_stops_auth_fallback_and_keeps_cache(self):
        legacy = self.write_legacy_cache()
        self.init_at(datetime(2026, 12, 9, 23, 30))
        unavailable = main.zeppHelper.TemporaryServiceError("检查令牌时服务暂时不可用")
        with (
            patch.object(main.zeppHelper, "check_app_token", side_effect=unavailable),
            patch.object(main.zeppHelper, "grant_app_token") as refresh,
            patch.object(main.zeppHelper, "login_access_token") as password_login,
        ):
            self.assertEqual(main.execute(), 1)

        refresh.assert_not_called()
        password_login.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), legacy)
        self.assertEqual(self.output.read_text(), "submitted_count=0\n")
        self.assertIn("全部失败", self.summary.read_text(encoding="utf-8"))

    def test_malformed_cache_does_not_block_an_existing_login_token(self):
        self.stored_tokens[self.account]["app_token"] = 12345
        self.stored_tokens["another@example.test"] = []
        self.write_legacy_cache()
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with (
            patch.object(main.zeppHelper, "check_app_token") as check,
            patch.object(main.zeppHelper, "grant_app_token", return_value=("refreshed-app-token", None)) as refresh,
            patch.object(main.zeppHelper, "post_fake_brand_data", return_value=(True, "success")),
        ):
            self.assertEqual(main.execute(), 0)

        check.assert_not_called()
        refresh.assert_called_once_with("test-login-token")
        decoded = json.loads(decrypt_token_cache(self.cache.read_bytes(), self.key))
        self.assertEqual(decoded[self.account]["app_token"], "refreshed-app-token")

    def test_partial_failure_keeps_new_valid_token_and_reports_successful_count(self):
        self.write_legacy_cache()
        self.config.update(USER=f"{self.account}#bob@example.test", PWD="test-password#other-test-password")
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with (
            patch.object(main.zeppHelper, "check_app_token", return_value=(False, "已失效")),
            patch.object(main.zeppHelper, "grant_app_token", return_value=("refreshed-app-token", None)),
            patch.object(main.zeppHelper, "post_fake_brand_data", return_value=(True, "success")),
            patch.object(main.zeppHelper, "login_access_token", return_value=(None, "登录失败")),
        ):
            self.assertEqual(main.execute(), 0)

        encrypted = self.cache.read_bytes()
        self.assertTrue(encrypted.startswith(TOKEN_CACHE_HEADER))
        decoded = json.loads(decrypt_token_cache(encrypted, self.key))
        self.assertEqual(decoded[self.account]["app_token"], "refreshed-app-token")
        self.assertEqual(self.output.read_text(), "submitted_count=1\n")
        self.assertIn("部分失败", self.summary.read_text(encoding="utf-8"))
        self.assertNotIn("refreshed-app-token", self.logs.getvalue())
        with self.assertRaises(ValueError):
            decrypt_token_cache(encrypted[:-1] + bytes([encrypted[-1] ^ 1]), self.key)

    def test_dry_run_may_refresh_in_memory_with_no_submission_cache_write_or_notification(self):
        legacy = self.write_legacy_cache()
        self.env["FORCE_DRY_RUN"] = "true"
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with (
            patch.object(main.zeppHelper, "check_app_token", return_value=(False, "已失效")),
            patch.object(main.zeppHelper, "grant_app_token", return_value=("refreshed-app-token", None)),
            patch.object(main.zeppHelper, "post_fake_brand_data") as post,
            patch.object(main, "push_to_push_plus") as notify,
        ):
            self.assertEqual(main.execute(), 0)

        post.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), legacy)
        self.assertEqual(self.output.read_text(), "submitted_count=0\n")
        self.assertIn("试运行", self.summary.read_text(encoding="utf-8"))

    def test_failed_login_preserves_unreadable_cache(self):
        data = b"unreadable-cache"
        self.cache.write_bytes(data)
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with patch.object(main.zeppHelper, "login_access_token", return_value=(None, "登录失败")):
            self.assertEqual(main.execute(), 1)
        self.assertEqual(self.cache.read_bytes(), data)

    def test_refresh_is_persisted_even_if_no_submission_succeeds(self):
        self.write_legacy_cache()
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with (
            patch.object(main.zeppHelper, "check_app_token", return_value=(False, "已失效")),
            patch.object(main.zeppHelper, "grant_app_token", return_value=("refreshed-app-token", None)),
            patch.object(main.zeppHelper, "post_fake_brand_data", return_value=(False, "服务未确认成功")),
        ):
            self.assertEqual(main.execute(), 1)

        decoded = json.loads(decrypt_token_cache(self.cache.read_bytes(), self.key))
        self.assertEqual(decoded[self.account]["app_token"], "refreshed-app-token")
        self.assertEqual(self.output.read_text(), "submitted_count=0\n")

    def test_pushplus_uses_https_and_ignores_external_message(self):
        self.config["PUSH_PLUS_TOKEN"] = "test-pushplus-token"
        self.init_at(datetime(2026, 12, 9, 23, 30))
        with patch.object(main.requests, "post") as send:
            send.return_value.status_code = 200
            send.return_value.json.return_value = {"code": 200, "msg": "secret-in-response"}
            main.push_plus("test-title", "test-content")

        self.assertEqual(send.call_args.args[0], "https://www.pushplus.plus/send")
        self.assertFalse(send.call_args.kwargs["allow_redirects"])
        self.assertNotIn("secret-in-response", self.logs.getvalue())
        self.assertNotIn("test-pushplus-token", self.logs.getvalue())

    def test_scheduled_notification_follows_planned_hour_after_delay(self):
        self.config.update(PUSH_PLUS_TOKEN="test-pushplus-token", PUSH_PLUS_HOUR=22)
        self.env["MIMOTION_SCHEDULED_HOUR"] = "22"
        self.init_at(datetime(2026, 12, 10, 15, 5))
        with patch.object(main, "push_plus") as notify:
            main.push_to_push_plus([], "test summary")
        notify.assert_called_once()

    def test_manual_notification_follows_actual_start_hour(self):
        self.config.update(PUSH_PLUS_TOKEN="test-pushplus-token", PUSH_PLUS_HOUR=22)
        self.init_at(datetime(2026, 12, 10, 15, 5))
        with patch.object(main, "push_plus") as notify:
            main.push_to_push_plus([], "test summary")
        notify.assert_not_called()

    def test_config_check_rejects_duplicate_normalized_accounts(self):
        self.config.update(USER="13800138000 # +8613800138000", PWD="test-one#test-two")
        self.env["CONFIG"] = json.dumps(self.config)
        with (
            patch.object(sys, "argv", ["main.py", "--check-config"]),
            self.assertRaises(SystemExit) as outcome,
        ):
            runpy.run_path(main.__file__, run_name="__main__")
        self.assertEqual(outcome.exception.code, 1)
        self.assertIn("USER 中存在重复账号", self.logs.getvalue())
        self.assertNotIn("13800138000", self.logs.getvalue())

    def test_cli_all_failed_returns_nonzero_without_logging_raw_exception(self):
        self.env["CONFIG"] = json.dumps(self.config)
        original_dir = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, original_dir)
        with (
            patch.object(sys, "argv", ["main.py"]),
            patch.object(main.zeppHelper, "login_access_token", side_effect=RuntimeError("secret-in-error")),
            self.assertRaises(SystemExit) as outcome,
        ):
            runpy.run_path(str(Path(main.__file__).resolve()), run_name="__main__")

        self.assertEqual(outcome.exception.code, 1)
        self.assertNotIn("secret-in-error", self.logs.getvalue())
        self.assertFalse(self.cache.exists())

    def test_config_check_does_not_read_tokens_or_use_network(self):
        self.env["CONFIG"] = json.dumps(self.config)
        with (
            patch.object(sys, "argv", ["main.py", "--check-config"]),
            patch.object(Path, "read_bytes", side_effect=AssertionError("cache read")),
            patch.object(main.zeppHelper, "login_access_token", side_effect=AssertionError("network call")),
            self.assertRaises(SystemExit) as outcome,
        ):
            runpy.run_path(main.__file__, run_name="__main__")
        self.assertEqual(outcome.exception.code, 0)
        self.assertIn("配置检查通过", self.logs.getvalue())


if __name__ == "__main__":
    unittest.main()
