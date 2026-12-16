# -*- coding: utf-8 -*-
import argparse
import concurrent.futures
import copy
import json
import math
import os
import random
import time
import uuid
from datetime import datetime
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

import pytz
import requests

from util.aes_help import decrypt_token_cache, encrypt_token_cache
import util.zepp_helper as zeppHelper


LOCAL_CONFIG_PATH = Path("config.local.json")
TOKEN_DATA_PATH = Path("encrypted_tokens.data")
TRUE_VALUES = {"1", "true", "yes", "y", "on"}
FALSE_VALUES = {"0", "false", "no", "n", "off", ""}
SIMPLE_ENV_KEYS = {
    "USER": "ZEPP_USER",
    "PWD": "ZEPP_PASSWORD",
    "MIN_STEP": "MIN_STEP",
    "MAX_STEP": "MAX_STEP",
    "MIN_SUBMISSION_STEP": "MIN_SUBMISSION_STEP",
    "STEP_MODE": "STEP_MODE",
    "FIXED_STEP": "FIXED_STEP",
    "PUSH_PLUS_TOKEN": "PUSH_PLUS_TOKEN",
    "PUSH_PLUS_HOUR": "PUSH_PLUS_HOUR",
    "PUSH_PLUS_MAX": "PUSH_PLUS_MAX",
    "SLEEP_GAP": "SLEEP_GAP",
    "USE_CONCURRENT": "USE_CONCURRENT",
    "DRY_RUN": "DRY_RUN",
}

time_bj = None
config = {}
aes_key = None
encrypt_support = False
user_tokens = {}
loaded_user_tokens = {}
user_tokens_lock = Lock()

PUSH_PLUS_TOKEN = ""
PUSH_PLUS_HOUR = None
PUSH_PLUS_MAX = 30
notification_hour = None
sleep_seconds = 5.0
users = ""
passwords = ""
min_step = 0
max_step = 0
use_concurrent = False
dry_run = False
step_mode = "random"
fixed_step = None


class ConfigError(ValueError):
    pass


def parse_int(raw, label):
    try:
        return int(raw)
    except (ValueError, TypeError, OverflowError):
        raise ConfigError(f"{label} 必须是整数") from None


def parse_hour(raw, label):
    if raw in (None, ""):
        return None
    hour = parse_int(raw, label)
    if not 0 <= hour <= 23:
        raise ConfigError(f"{label} 必须在 0 到 23 之间")
    return hour


def get_int_value_default(_config: dict, _key, default):
    return parse_int(_config.get(_key, default), _key)


def get_bool_value(_config: dict, key: str, default: bool = False) -> bool:
    raw = _config.get(key, default)
    return parse_bool(raw, key)


def parse_bool(raw, label: str) -> bool:
    if isinstance(raw, bool):
        return raw
    value = str(raw).strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ConfigError(f"{label} 必须是布尔值，例如 True/False")


def get_min_max_by_time(hour=None, minute=None):
    if hour is None:
        hour = time_bj.hour
    if minute is None:
        minute = time_bj.minute
    time_rate = min((hour * 60 + minute) / (22 * 60), 1)
    min_config_step = get_int_value_default(config, "MIN_STEP", 18000)
    max_config_step = get_int_value_default(config, "MAX_STEP", 25000)
    return int(time_rate * min_config_step), int(time_rate * max_config_step)


def resolve_step_plan(_config: dict):
    mode = str(_config.get("STEP_MODE", "random")).strip().lower()
    if mode not in ("random", "fixed"):
        raise ConfigError("STEP_MODE 只支持 random 或 fixed")

    submission_floor = get_int_value_default(_config, "MIN_SUBMISSION_STEP", 0)
    if submission_floor < 0:
        raise ConfigError("MIN_SUBMISSION_STEP 必须是非负整数")

    if mode == "fixed":
        raw_step = _config.get("FIXED_STEP", _config.get("STEP"))
        if raw_step in (None, ""):
            raise ConfigError("STEP_MODE=fixed 时必须配置 FIXED_STEP")
        step = parse_int(raw_step, "FIXED_STEP")
        if step < 0:
            raise ConfigError("FIXED_STEP 必须是非负整数")
        if step < submission_floor:
            raise ConfigError("FIXED_STEP 不能小于 MIN_SUBMISSION_STEP")
        return mode, step, step, step

    if submission_floor > get_int_value_default(_config, "MAX_STEP", 25000):
        raise ConfigError("MIN_SUBMISSION_STEP 不能大于 MAX_STEP")
    min_value, max_value = get_min_max_by_time()
    if min_value > max_value:
        raise ConfigError("当前计算出的步数范围不正确，请检查 MIN_STEP/MAX_STEP")
    return mode, None, max(min_value, submission_floor), max(max_value, submission_floor)


def generate_step(min_step_value, max_step_value):
    if step_mode == "fixed":
        return str(fixed_step)
    return str(random.randint(min_step_value, max_step_value))


def desensitize_user_name(user):
    user = "".join(char for char in user if char.isprintable())
    if len(user) < 4:
        return "***"
    if len(user) <= 8:
        ln = max(math.floor(len(user) / 3), 1)
        return f"{user[:ln]}***{user[-ln:]}"
    return f"{user[:3]}****{user[-4:]}"


def get_beijing_time():
    return datetime.now(pytz.timezone("Asia/Shanghai"))


def format_now():
    return get_beijing_time().strftime("%Y-%m-%d %H:%M:%S")


def get_time():
    current_time = get_beijing_time()
    return "%.0f" % (current_time.timestamp() * 1000)


def push_plus(title, content):
    request_url = "https://www.pushplus.plus/send"
    data = {
        "token": PUSH_PLUS_TOKEN,
        "title": title,
        "content": content,
        "template": "html",
        "channel": "wechat",
    }
    try:
        response = requests.post(request_url, data=data, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            print(f"pushplus 推送失败，status: {response.status_code}")
            return
        result = response.json()
        if isinstance(result, dict) and result.get("code") == 200:
            print("pushplus 推送完成")
        else:
            print("pushplus 返回推送失败")
    except (requests.RequestException, ValueError) as err:
        print(f"pushplus 推送异常：{type(err).__name__}")


def normalize_user(user):
    user = str(user).strip()
    if not user or user.startswith("+86") or "@" in user:
        return user
    return "+86" + user


def get_cached_text(token_info, key):
    value = token_info.get(key)
    if isinstance(value, str) and value.isprintable() and value == value.strip():
        return value or None
    return None


class MiMotionRunner:
    def __init__(self, _user, _passwd):
        self.user_id = None
        self.device_id = str(uuid.uuid4())
        user = normalize_user(_user)
        password = str(_passwd).strip()
        self.invalid = False
        self.log_str = ""
        if user == "" or password == "":
            self.error = "用户名或密码为空"
            self.invalid = True
        self.password = password
        self.user = user
        self.is_phone = self.user.startswith("+86")

    def login(self):
        with user_tokens_lock:
            user_token_info = user_tokens.get(self.user, {}).copy()
        self.device_id = get_cached_text(user_token_info, "device_id") or self.device_id
        user_id = user_token_info.get("user_id")
        self.user_id = user_id if type(user_id) is int else get_cached_text(user_token_info, "user_id")

        app_token = get_cached_text(user_token_info, "app_token")
        if app_token and self.user_id is not None:
            ok, msg = zeppHelper.check_app_token(app_token, self.user_id)
            if ok:
                self.log_str += "使用已加密保存的 app_token\n"
                return app_token
            self.log_str += f"app_token 失效：{msg}\n"

        login_token = get_cached_text(user_token_info, "login_token")
        if login_token and self.user_id is not None:
            app_token, msg = zeppHelper.grant_app_token(login_token)
            if app_token:
                self.log_str += "重新获取 app_token 成功\n"
                return self.store_tokens(user_token_info, app_token)
            self.log_str += f"login_token 失效：{msg}\n"

        access_token = get_cached_text(user_token_info, "access_token")
        if access_token:
            login_token, app_token, user_id, msg = zeppHelper.grant_login_tokens(
                access_token, self.device_id, self.is_phone
            )
            if login_token:
                self.log_str += "重新获取 login_token 成功\n"
                return self.store_tokens(
                    user_token_info, app_token, login_token=login_token,
                    login_token_time=get_time(), user_id=user_id,
                )
            self.log_str += f"access_token 失效：{msg}\n"

        access_token, msg = zeppHelper.login_access_token(self.user, self.password)
        if access_token is None:
            self.log_str += f"登录获取 access_token 失败：{msg}\n"
            return None

        login_token, app_token, user_id, msg = zeppHelper.grant_login_tokens(access_token, self.device_id, self.is_phone)
        if login_token is None:
            self.log_str += f"access_token 换取 login_token 失败：{msg}\n"
            return None

        acquired_at = get_time()
        return self.store_tokens(
            {}, app_token, access_token=access_token, login_token=login_token, user_id=user_id,
            access_token_time=acquired_at, login_token_time=acquired_at,
        )

    def store_tokens(self, token_info, app_token, **updates):
        token_info.update(updates)
        token_info.update(app_token=app_token, app_token_time=get_time(), device_id=self.device_id)
        self.user_id = token_info["user_id"]
        with user_tokens_lock:
            user_tokens[self.user] = token_info
        return app_token

    def login_and_post_step(self, min_step_value, max_step_value):
        if self.invalid:
            return "账号或密码配置有误", False

        app_token = self.login()
        if app_token is None:
            return "登录失败", False

        step = generate_step(min_step_value, max_step_value)
        self.log_str += f"步数模式：{step_mode}，范围：{min_step_value}~{max_step_value}，本次步数：{step}\n"
        if dry_run:
            return f"DRY_RUN 已开启，仅验证登录，不提交步数：{step}", True

        ok, msg = zeppHelper.post_fake_brand_data(step, app_token, self.user_id, time_bj.date())
        return f"提交步数：{step}，结果：{msg}", ok


def push_to_push_plus(exec_results, summary):
    if not PUSH_PLUS_TOKEN or PUSH_PLUS_TOKEN == "NO":
        return
    if PUSH_PLUS_HOUR is not None and notification_hour != PUSH_PLUS_HOUR:
        print(f"PushPlus 推送时段为 {PUSH_PLUS_HOUR} 时，本次时段为 {notification_hour} 时，跳过推送")
        return

    html = f"<div>{escape(summary)}</div>"
    if len(exec_results) >= PUSH_PLUS_MAX:
        html += "<div>账号数量过多，详细情况请前往 GitHub Actions 查看。</div>"
    else:
        html += "<ul>"
        for exec_result in exec_results:
            result_word = "成功" if exec_result["success"] is True else "失败"
            html += (
                f"<li><span>账号：{escape(desensitize_user_name(exec_result['user']))}</span>"
                f" 刷步数{result_word}，结果：{escape(exec_result['msg'])}</li>"
            )
        html += "</ul>"
    push_plus(f"{format_now()} 刷步数通知", html)


def run_single_account(total, idx, user_mi, passwd_mi):
    idx_info = f"[{idx + 1}/{total}]" if idx is not None else ""
    log_str = f"[{format_now()}]\n{idx_info}账号：{desensitize_user_name(user_mi)}\n"
    runner = MiMotionRunner(user_mi, passwd_mi)
    try:
        exec_msg, success = runner.login_and_post_step(min_step, max_step)
    except zeppHelper.TemporaryServiceError as err:
        exec_msg, success = str(err), False
    except Exception as err:
        exec_msg, success = f"执行异常：{type(err).__name__}", False
    print(f"{log_str}{runner.log_str}{exec_msg}\n")
    return {"user": user_mi, "success": success, "msg": exec_msg}


def record_actions_result(summary, submitted_count):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as output:
            output.write(f"submitted_count={submitted_count}\n")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as output:
            output.write(f"## MiMotion\n\n{summary}\n")


def execute():
    user_list = users.split("#")
    passwd_list = passwords.split("#")
    exec_results = []
    idx, total = 0, len(user_list)

    if use_concurrent:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(total, 8)) as executor:
            exec_results = list(
                executor.map(
                    lambda x: run_single_account(total, x[0], *x[1]),
                    enumerate(zip(user_list, passwd_list)),
                )
            )
    else:
        for user_mi, passwd_mi in zip(user_list, passwd_list):
            exec_results.append(run_single_account(total, idx, user_mi, passwd_mi))
            idx += 1
            if idx < total:
                time.sleep(sleep_seconds)

    success_count = sum(1 for result in exec_results if result["success"] is True)
    status = "全部失败"
    if success_count:
        status = "全部成功" if success_count == total else "部分失败"
    mode = "试运行" if dry_run else "正式运行"
    summary = (
        f"{time_bj.date()}（北京时间） · {mode} · {status}\n\n"
        f"执行账号总数：{total}，成功：{success_count}，失败：{total - success_count}"
    )
    print(summary)
    try:
        if encrypt_support and not dry_run:
            persist_user_tokens()
    finally:
        record_actions_result(summary, 0 if dry_run else success_count)
    if not dry_run:
        push_to_push_plus(exec_results, summary)
    return 0 if success_count else 1


def prepare_user_tokens() -> dict:
    if TOKEN_DATA_PATH.exists():
        data = TOKEN_DATA_PATH.read_bytes()
        try:
            decrypted_data = decrypt_token_cache(data, aes_key)
            tokens = json.loads(decrypted_data.decode("utf-8"))
            if not isinstance(tokens, dict):
                raise ValueError("invalid token cache shape")
            return {user: token for user, token in tokens.items() if isinstance(token, dict)}
        except ValueError:
            print("密钥不正确或者加密内容损坏，放弃已缓存 token")
            return {}
    return {}


def persist_user_tokens():
    if user_tokens == loaded_user_tokens:
        return

    plaintext = json.dumps(user_tokens, ensure_ascii=False).encode("utf-8")
    ciphertext = encrypt_token_cache(plaintext, aes_key)
    pending_path = None
    try:
        with NamedTemporaryFile(dir=TOKEN_DATA_PATH.parent, prefix=".mimotion-tokens-", delete=False) as tmp:
            pending_path = Path(tmp.name)
            tmp.write(ciphertext)
        pending_path.replace(TOKEN_DATA_PATH)
    finally:
        if pending_path is not None:
            pending_path.unlink(missing_ok=True)


def load_config_from_env_or_file(config_path=None) -> dict:
    raw_config = os.environ.get("CONFIG")
    if raw_config:
        return parse_config_json(raw_config, "CONFIG")

    simple_config = load_simple_config_from_env()
    if simple_config:
        print("未检测到 CONFIG，改用新手模式 Secrets/Variables")
        return simple_config

    local_config_path = Path(config_path) if config_path else LOCAL_CONFIG_PATH
    if local_config_path.exists():
        print(f"未检测到环境变量 CONFIG，改用本地配置：{local_config_path}")
        return parse_config_json(local_config_path.read_text(encoding="utf-8"), "本地配置")

    raise ConfigError(f"未配置 CONFIG 环境变量，也未找到 {local_config_path}")


def parse_config_json(raw_config, source):
    try:
        values = json.loads(raw_config)
    except json.JSONDecodeError as err:
        raise ConfigError(f"{source} 的 JSON 格式不正确（第 {err.lineno} 行，第 {err.colno} 列）") from None
    if not isinstance(values, dict):
        raise ConfigError(f"{source} 必须是 JSON 对象")
    return values


def load_simple_config_from_env() -> dict:
    if not os.environ.get("ZEPP_USER") and not os.environ.get("ZEPP_PASSWORD"):
        return {}
    simple_config = {}
    for config_key, env_key in SIMPLE_ENV_KEYS.items():
        value = os.environ.get(env_key)
        if value not in (None, ""):
            simple_config[config_key] = value
    return simple_config


def validate_config(_config: dict):
    required = ["USER", "PWD"]
    missing = [key for key in required if not str(_config.get(key) or "").strip()]
    if missing:
        raise ConfigError(f"缺少必要配置：{', '.join(missing)}")

    user_list = str(_config["USER"]).split("#")
    passwd_list = str(_config["PWD"]).split("#")
    if len(user_list) != len(passwd_list):
        raise ConfigError(f"账号数量[{len(user_list)}]和密码数量[{len(passwd_list)}]不匹配")
    if any(not item.strip() for item in user_list) or any(not item.strip() for item in passwd_list):
        raise ConfigError("USER/PWD 中存在空账号或空密码，请检查 # 分隔内容")
    if len({normalize_user(user) for user in user_list}) != len(user_list):
        raise ConfigError("USER 中存在重复账号，请检查手机号和 +86 格式")

    min_config_step = get_int_value_default(_config, "MIN_STEP", 18000)
    max_config_step = get_int_value_default(_config, "MAX_STEP", 25000)
    if min_config_step < 0 or max_config_step < 0:
        raise ConfigError("MIN_STEP 和 MAX_STEP 必须是非负整数")
    if min_config_step > max_config_step:
        raise ConfigError("MIN_STEP 不能大于 MAX_STEP")

    push_plus_max = get_int_value_default(_config, "PUSH_PLUS_MAX", 30)
    if push_plus_max <= 0:
        raise ConfigError("PUSH_PLUS_MAX 必须大于 0")


def parse_sleep_gap(raw):
    if raw in (None, ""):
        return 5.0
    try:
        seconds = float(raw)
    except (ValueError, TypeError, OverflowError):
        raise ConfigError("SLEEP_GAP 必须是非负有限数字") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise ConfigError("SLEEP_GAP 必须是非负有限数字")
    return seconds


def init_runtime(args=None):
    global time_bj, config, aes_key, encrypt_support, user_tokens, loaded_user_tokens
    global PUSH_PLUS_TOKEN, PUSH_PLUS_HOUR, PUSH_PLUS_MAX, notification_hour, sleep_seconds
    global users, passwords, min_step, max_step, use_concurrent, dry_run
    global step_mode, fixed_step

    time_bj = get_beijing_time()
    config = load_config_from_env_or_file(args.config if args else None)
    validate_config(config)

    PUSH_PLUS_TOKEN = config.get("PUSH_PLUS_TOKEN", "")
    PUSH_PLUS_HOUR = parse_hour(config.get("PUSH_PLUS_HOUR"), "PUSH_PLUS_HOUR")
    scheduled_hour = parse_hour(os.environ.get("MIMOTION_SCHEDULED_HOUR"), "MIMOTION_SCHEDULED_HOUR")
    notification_hour = time_bj.hour if scheduled_hour is None else scheduled_hour
    PUSH_PLUS_MAX = get_int_value_default(config, "PUSH_PLUS_MAX", 30)
    sleep_seconds = parse_sleep_gap(config.get("SLEEP_GAP"))
    users = str(config.get("USER"))
    passwords = str(config.get("PWD"))
    step_mode, fixed_step, min_step, max_step = resolve_step_plan(config)
    use_concurrent = get_bool_value(config, "USE_CONCURRENT", False)
    dry_run = get_bool_value(config, "DRY_RUN", False)
    force_dry_run = os.environ.get("FORCE_DRY_RUN")
    if force_dry_run not in (None, ""):
        dry_run = parse_bool(force_dry_run, "FORCE_DRY_RUN")
    if args and args.dry_run:
        dry_run = True

    raw_aes_key = os.environ.get("AES_KEY") or str(config.get("AES_KEY") or "")
    aes_key = raw_aes_key.encode("utf-8")
    if aes_key and len(aes_key) != 16:
        raise ConfigError("AES_KEY 必须是 16 字节")
    encrypt_support = bool(aes_key)
    user_tokens = prepare_user_tokens() if encrypt_support and not (args and args.check_config) else {}
    loaded_user_tokens = copy.deepcopy(user_tokens)
    if not encrypt_support:
        print("未设置 AES_KEY，跳过加密 token 缓存")

    if use_concurrent:
        print("已开启多账号并发执行")
    else:
        print(f"多账号执行间隔：{sleep_seconds} 秒")
    print(f"步数模式：{step_mode}，本次范围：{min_step}~{max_step}")
    if dry_run:
        print("DRY_RUN 已开启：会验证登录并计算步数，但不会提交步数")


def parse_args():
    parser = argparse.ArgumentParser(description="Run MiMotion step sync.")
    parser.add_argument("--config", help="本地配置文件路径，默认 config.local.json")
    parser.add_argument("--check-config", action="store_true", help="只检查配置，不登录、不提交步数")
    parser.add_argument("--dry-run", action="store_true", help="强制试运行，只登录和计算步数，不提交步数")
    return parser.parse_args()


if __name__ == "__main__":
    try:
        cli_args = parse_args()
        init_runtime(cli_args)
        if cli_args.check_config:
            print("配置检查通过")
            raise SystemExit(0)
        raise SystemExit(execute())
    except ConfigError as err:
        print(f"配置错误：{err}")
        raise SystemExit(1)
    except Exception as err:
        print(f"任务异常：{type(err).__name__}")
        raise SystemExit(1)
