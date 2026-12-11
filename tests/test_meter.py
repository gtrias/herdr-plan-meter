import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
import urllib.parse
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meter  # noqa: E402

NOW = 1_800_000_000.0
EN = meter.View({"lang": "en"})
KO = meter.View({"lang": "ko", "icons": "nerd"})

# Trimmed response shapes as the endpoints returned them in 2026-09.
CLAUDE = {
    "five_hour": {"utilization": 8.0, "resets_at": "2027-01-15T08:40:00.604354+00:00"},
    "seven_day": {"utilization": 21.0, "resets_at": "2027-01-18T15:00:00.604385+00:00"},
    "seven_day_opus": None,
    "limits": [
        {"kind": "session", "percent": 8, "resets_at": "2027-01-15T08:40:00+00:00", "scope": None},
        {"kind": "weekly_scoped", "percent": 18, "resets_at": "2027-01-18T15:00:00+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}},
    ],
}
ZAI = {"data": {"limits": [
    {"type": "TOKENS_LIMIT", "percentage": 37.5},
    {"type": "TIME_LIMIT", "percentage": 91.0},
    {"type": "OTHER_LIMIT", "percentage": 12.0},
]
}}
CREDIT_ZAI = {"data": {"limits": [
    {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 40,
     "nextResetTime": 1800003600000},
    {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 60,
     "nextResetTime": 1800604800000},
]}}
DEEPSEEK = {
    "is_available": True,
    "balance_infos": [
        {"currency": "USD", "total_balance": "19.39", "granted_balance": "0.00",
         "topped_up_balance": "19.39"},
    ],
}
CODEX = {
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": 1789463537},
        "secondary_window": {"used_percent": 4, "limit_window_seconds": 604800, "reset_at": 1789811340},
    },
}
# The Token Plan console gateway envelope as it answered in 2026-11: the business payload
# under data.DataV2.data.data, percentages as fractions of 1.
QWEN = {"code": "200", "data": {"DataV2": {"data": {"data": {
    "per5HourPercentage": 0.08, "per5HourResetTime": 1800003600000,
    "per1WeekPercentage": 0.31, "per1WeekResetTime": 1800604800000,
}}}}, "successResponse": True}
# older plan generation: the payload arrives as a JSON string inside data.Data, and the
# percentages are 0…100 rather than fractions
QWEN_MONTHLY = {"code": "200", "data": {"Data": json.dumps(
    {"DataV2": {"data": {"data": {"per1MonthPercentage": 42, "per1MonthResetTime": 1802500000000}}}})}}
NO_LOGIN = {"error": {"code": "nologin"}}


def reading(windows, fetched_at=NOW - 30, **extra):
    return {"windows": windows, "fetched_at": fetched_at, **extra}


class Parsing(unittest.TestCase):
    def test_claude_windows(self):
        wins = meter.parse_claude(CLAUDE)
        self.assertEqual([(w["kind"], w.get("model"), w["used"]) for w in wins],
                         [("session", None, 8.0), ("weekly", None, 21.0), ("weekly", "Fable", 18)])
        self.assertAlmostEqual(wins[0]["resets_at"], 1800002400.604354)

    def test_claude_unknown_shape(self):
        with self.assertRaises(meter.FetchError) as ctx:
            meter.parse_claude({"something_new": {}})
        self.assertEqual(ctx.exception.code, "format")

    def test_codex_windows(self):
        wins = meter.parse_codex(CODEX)
        self.assertEqual([(w["kind"], w["used"], w["resets_at"]) for w in wins],
                         [("session", 0, 1789463537), ("weekly", 4, 1789811340)])

    def test_zai_uses_coding_plan_token_limit_only(self):
        self.assertEqual(meter.parse_zai(ZAI), [{"kind": "session", "used": 37.5, "resets_at": None}])

    def test_zai_credit_limits_map_to_session_and_weekly_windows(self):
        self.assertEqual(
            meter.parse_zai(CREDIT_ZAI),
            [
                {"kind": "session", "used": 40, "resets_at": 1800003600},
                {"kind": "weekly", "used": 60, "resets_at": 1800604800},
            ],
        )

    def test_fetch_zai_reads_pi_credential_and_calls_quota_endpoint(self):
        with tempfile.TemporaryDirectory() as home:
            auth_path = Path(home) / ".pi" / "agent" / "auth.json"
            auth_path.parent.mkdir(parents=True)
            auth_path.write_text(json.dumps({"zai": {"key": "test-zai-key"}}))
            with mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch.object(meter, "http_json", return_value=ZAI) as request:
                result = meter.fetch_zai()
        request.assert_called_once_with(
            "https://api.z.ai/api/monitor/usage/quota/limit",
            {"Authorization": "test-zai-key", "Accept-Language": "en-US,en"},
            "Z.AI",
        )
        self.assertEqual(result["windows"], [{"kind": "session", "used": 37.5, "resets_at": None}])

    def test_fetch_codex_reads_auth_json_and_calls_usage_endpoint(self):
        with tempfile.TemporaryDirectory() as home:
            auth_path = Path(home) / "auth.json"
            auth_path.write_text(json.dumps({
                "tokens": {"access_token": "sk-codex", "account_id": "acct-1"}}))
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(meter, "http_json", return_value=CODEX) as request:
                result = meter.fetch_codex()
        request.assert_called_once_with(
            "https://chatgpt.com/backend-api/wham/usage",
            {"Authorization": "Bearer sk-codex", "ChatGPT-Account-Id": "acct-1"},
            "Codex",
        )
        self.assertEqual(result["plan"], "Plus")
        self.assertEqual([(w["kind"], w["used"]) for w in result["windows"]],
                         [("session", 0), ("weekly", 4)])

    def test_fetch_codex_without_account_id_omits_the_header(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "auth.json").write_text(json.dumps({"tokens": {"access_token": "sk-codex"}}))
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(meter, "http_json", return_value=CODEX) as request:
                meter.fetch_codex()
        self.assertEqual(request.call_args[0][1], {"Authorization": "Bearer sk-codex"})

    def test_fetch_codex_without_auth_is_nologin(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            with self.assertRaises(meter.FetchError) as ctx:
                meter.fetch_codex()
        self.assertEqual(ctx.exception.code, "nologin")

    def test_window_kind(self):
        self.assertEqual(meter.window_kind(None, "weekly"), {"kind": "weekly"})
        self.assertEqual(meter.window_kind(3 * 3600, "session"), {"kind": "hours", "n": 3})
        self.assertEqual(meter.window_kind(30 * 86400, "weekly"), {"kind": "days", "n": 30})

    def test_window_kind_boundaries(self):
        # a 5 hour window is the session; 6 to 8 days is the weekly window; in between it is named by length
        self.assertEqual(meter.window_kind(5 * 3600, "weekly"), {"kind": "session"})
        self.assertEqual(meter.window_kind(4.6 * 3600, "weekly"), {"kind": "session"})
        self.assertEqual(meter.window_kind(47 * 3600, "session"), {"kind": "hours", "n": 47})
        self.assertEqual(meter.window_kind(48 * 3600, "session"), {"kind": "days", "n": 2})
        self.assertEqual(meter.window_kind(47.6 * 3600, "session"), {"kind": "hours", "n": 48})
        self.assertEqual(meter.window_kind(6 * 86400, "session"), {"kind": "weekly"})
        self.assertEqual(meter.window_kind(8 * 86400, "session"), {"kind": "weekly"})
        self.assertEqual(meter.window_kind(9 * 86400, "session"), {"kind": "days", "n": 9})
        self.assertEqual(meter.window_kind(5 * 86400, "session"), {"kind": "days", "n": 5})
        self.assertEqual(meter.window_kind(9.6 * 86400, "session"), {"kind": "days", "n": 10})

    def test_to_epoch(self):
        self.assertEqual(meter.to_epoch(1789463537), 1789463537)
        self.assertEqual(meter.to_epoch(1789463537000), 1789463537)
        self.assertEqual(meter.to_epoch("2026-09-15T00:00:00Z"), 1789430400)
        self.assertIsNone(meter.to_epoch("not a date"))

    def test_claude_plan(self):
        self.assertEqual(meter.claude_plan({"rateLimitTier": "default_claude_max_20x"}), "Max 20x")
        self.assertEqual(meter.claude_plan({"subscriptionType": "pro"}), "Pro")

    def test_deepseek_balance(self):
        self.assertEqual(meter.parse_deepseek(DEEPSEEK),
                         {"amount": 19.39, "currency": "USD", "granted": 0.0,
                          "topped_up": 19.39, "available": True})
        self.assertFalse(meter.parse_deepseek({**DEEPSEEK, "is_available": False})["available"])

    def test_deepseek_unknown_shape(self):
        for bad in ({}, {"balance_infos": []}, {"balance_infos": [{"currency": "USD"}]}, "nope"):
            with self.assertRaises(meter.FetchError) as ctx:
                meter.parse_deepseek(bad)
            self.assertEqual(ctx.exception.code, "format")

    def test_fetch_deepseek_reads_env_key_and_balance_endpoint(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
                mock.patch.object(meter, "http_json", return_value=DEEPSEEK) as request:
            result = meter.fetch_deepseek()
        request.assert_called_once_with("https://api.deepseek.com/user/balance",
                                        {"Authorization": "Bearer sk-test", "Accept": "application/json"},
                                        "DeepSeek")
        self.assertEqual(result, {"plan": "API", "windows": [], "balance": meter.parse_deepseek(DEEPSEEK)})

    def test_fetch_deepseek_rejected_key(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-bad"}), \
                mock.patch.object(meter, "http_json", side_effect=meter.FetchError("expired", cli="DeepSeek")):
            with self.assertRaises(meter.FetchError) as ctx:
                meter.fetch_deepseek()
        self.assertEqual(ctx.exception.code, "badkey")

    def test_fetch_deepseek_without_a_key_is_nologin(self):
        clean = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        with mock.patch.dict(os.environ, {**clean, "HERDR_PLUGIN_CONFIG_DIR": "/nonexistent",
                                          "OMP_AGENT_DIR": "/nonexistent"}):
            with self.assertRaises(meter.FetchError) as ctx:
                meter.fetch_deepseek()
        self.assertEqual(ctx.exception.code, "nologin")

    def test_deepseek_key_comes_from_omps_credential_store(self):
        with tempfile.TemporaryDirectory() as home:
            agent = Path(home) / "agent"
            agent.mkdir()
            conn = sqlite3.connect(agent / "agent.db")
            conn.execute("create table auth_credentials (provider text, credential_type text, data text,"
                         " disabled_cause text, updated_at real)")
            conn.execute("insert into auth_credentials values ('deepseek', 'api_key', ?, null, 2)",
                         (json.dumps({"key": "sk-omp"}),))
            conn.execute("insert into auth_credentials values ('deepseek', 'api_key', ?, 'deleted by user', 3)",
                         (json.dumps({"key": "sk-deleted"}),))
            conn.commit()
            conn.close()
            clean = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            with mock.patch.dict(os.environ, {**clean, "OMP_AGENT_DIR": str(agent),
                                              "HERDR_PLUGIN_CONFIG_DIR": str(Path(home) / "cfg")}):
                self.assertEqual(meter.deepseek_key(), "sk-omp")

    def test_deepseek_key_from_plugin_config(self):
        with tempfile.TemporaryDirectory() as cfg:
            (Path(cfg) / "config.toml").write_text('deepseek_key = "sk-config"\n')
            clean = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            with mock.patch.dict(os.environ, {**clean, "HERDR_PLUGIN_CONFIG_DIR": cfg,
                                              "OMP_AGENT_DIR": "/nonexistent"}):
                self.assertEqual(meter.deepseek_key(), "sk-config")

class QwenTokenPlan(unittest.TestCase):
    """The Token Plan quota lives behind the console gateway: cookie in, JSON envelope out.
    Only the credential plumbing and the envelope walking are tested here — the network is
    always a stand-in."""

    def env(self, home, key=None, cookie=None):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("ALIBABA_TOKEN_PLAN_API_KEY", "BAILIAN_TOKEN_PLAN_API_KEY")}
        env = {**clean, "OMP_AGENT_DIR": home, "HERDR_PLUGIN_CONFIG_DIR": str(Path(home) / "cfg")}
        if key is not None:
            env["ALIBABA_TOKEN_PLAN_API_KEY"] = key
        return mock.patch.dict(os.environ, env)

    def test_credential_forms(self):
        with tempfile.TemporaryDirectory() as home:
            with self.env(home, key=json.dumps({"token": "sk-sp-x", "cookie": "a=1; b=2"})):
                self.assertEqual(meter.qwen_credential(), ("a=1; b=2", ["alibaba", "qwen"]))
            cn = json.dumps({"token": "sk-sp-x", "cookie": "a=1", "baseUrl": meter.QWEN_CN_BASE_URL})
            with self.env(home, key=cn):
                self.assertEqual(meter.qwen_credential(), ("a=1", ["cn"]))
            with self.env(home, key="sk-sp-bare-key-no-cookie"):
                with self.assertRaises(meter.FetchError) as ctx:
                    meter.qwen_credential()
                self.assertEqual(ctx.exception.code, "nologin")
            with self.env(home):
                with self.assertRaises(meter.FetchError) as ctx:
                    meter.qwen_credential()
                self.assertEqual(ctx.exception.code, "nologin")

    def test_cookie_from_plugin_config(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / "cfg"
            cfg.mkdir()
            (cfg / "config.toml").write_text('alibaba_cookie = "c=3"\nalibaba_console = "qwen"\n')
            with self.env(home):
                self.assertEqual(meter.qwen_credential(), ("c=3", ["qwen"]))

    def test_windows_from_the_current_envelope(self):
        wins = meter.parse_qwen(meter.qwen_unwrap(QWEN["data"]))
        self.assertEqual([(w["kind"], w["used"], w["resets_at"]) for w in wins],
                         [("session", 8.0, 1800003600), ("weekly", 31.0, 1800604800)])

    def test_windows_from_the_older_envelope(self):
        wins = meter.parse_qwen(meter.qwen_unwrap(QWEN_MONTHLY["data"]))
        self.assertEqual(wins, [{"kind": "days", "n": 30, "used": 42.0, "resets_at": 1802500000}])

    def test_unwrap_falls_back_to_the_envelope(self):
        self.assertEqual(meter.qwen_unwrap({"per5HourPercentage": 0.5}), {"per5HourPercentage": 0.5})
        self.assertEqual(meter.qwen_unwrap("nope"), {})

    def test_parse_without_any_window_is_format(self):
        for payload in ({}, {"per5HourPercentage": "0.5"}, {"per5HourPercentage": -1}):
            with self.assertRaises(meter.FetchError) as ctx:
                meter.parse_qwen(payload)
            self.assertEqual(ctx.exception.code, "format")

    def test_sec_token_sources(self):
        console = meter.QWEN_CONSOLES["alibaba"]
        calls = []

        def html_page(url, headers, cli, body=None, agent=None):
            calls.append((url, headers.get("Sec-Fetch-Mode")))
            if url == console["dashboard"]:
                return 200, '<script>window.ALIYUN_CONSOLE_CONFIG={SEC_TOKEN:"tok-html"}</script>'
            return 200, '{"code":"ConsoleNeedLogin"}'
        with mock.patch.object(meter, "http_raw", side_effect=html_page):
            self.assertEqual(meter.qwen_sec_token(console, "cookie"), "tok-html")
        # the shell only server-renders SEC_TOKEN for a request that looks like a document navigation
        self.assertEqual(calls, [(console["dashboard"], "navigate")])

        def user_info(url, headers, cli, body=None, agent=None):
            calls.append(url)
            if url == console["session"]:
                return 200, json.dumps({"data": {"secToken": "tok-json"}})
            return 200, "<html><body>a login page</body></html>"
        calls.clear()
        with mock.patch.object(meter, "http_raw", side_effect=user_info):
            self.assertEqual(meter.qwen_sec_token(console, "cookie"), "tok-json")
        self.assertEqual(calls, [console["dashboard"], console["session"]])

        calls.clear()
        with mock.patch.object(meter, "http_raw", side_effect=user_info):
            self.assertEqual(meter.qwen_sec_token(console, "sec_token=tok-cookie; a=1"), "tok-cookie")
        self.assertEqual(calls, [])  # the cookie token wins and costs no request

        dead = lambda url, headers, cli, body=None, agent=None: (200, '{"code":"ConsoleNeedLogin"}')
        with mock.patch.object(meter, "http_raw", side_effect=dead):
            self.assertIsNone(meter.qwen_sec_token(console, "a=1"))  # the gateway decides

    def test_fetch_reads_credential_and_calls_the_gateway(self):
        seen = []

        def reply(url, headers, cli, body=None, agent=None):
            seen.append((url, headers, body, agent))
            if url == meter.QWEN_CONSOLES["alibaba"]["dashboard"]:
                return 200, '<script>window.ALIYUN_CONSOLE_CONFIG={SEC_TOKEN:"tok+&="}</script>'
            return 200, json.dumps(QWEN)
        with tempfile.TemporaryDirectory() as home:
            with self.env(home, key=json.dumps(
                    {"token": "sk-sp-x", "cookie": "login_aliyunid_csrf=tk; cna=cn; a=1"})), \
                    mock.patch.object(meter, "http_raw", side_effect=reply):
                result = meter.fetch_qwen()
        self.assertEqual(result["plan"], "Token Plan")
        self.assertEqual([(w["kind"], w["used"]) for w in result["windows"]],
                         [("session", 8.0), ("weekly", 31.0)])
        usage_url, headers, body, agent = seen[-1]
        self.assertEqual(usage_url, meter.QWEN_CONSOLES["alibaba"]["usage"])
        self.assertEqual(agent, meter.BROWSER_UA)  # the console rejects a non-browser UA
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
        self.assertEqual(form["product"], "sfm_bailian")
        self.assertEqual(form["action"], "IntlBroadScopeAspnGateway")
        self.assertEqual(form["region"], "ap-southeast-1")
        self.assertEqual(form["language"], "en-US")
        self.assertEqual(urllib.parse.unquote(form["sec_token"]), "tok+&=")
        params = json.loads(form["params"])
        self.assertEqual(params["Api"], meter.QWEN_USAGE_API)
        cp = params["Data"]["cornerstoneParam"]
        self.assertEqual(cp["consoleSite"], "MODELSTUDIO_ALBABACLOUD")  # Alibaba's live spelling
        self.assertNotIn("switchAgent", cp)  # a captured one breaks every other account
        self.assertEqual(cp["X-Anonymous-Id"], "cn")
        self.assertEqual(headers["Cookie"], "login_aliyunid_csrf=tk; cna=cn; a=1")
        self.assertEqual(headers["x-xsrf-token"], "tk")

    def test_fetch_tries_both_intl_portal_surfaces(self):
        # the same plan is sold through the Alibaba Cloud console and its QwenCloud rebrand;
        # only one of them knows the cookie, so the first denial is the other's chance
        tried = []

        def reply(url, headers, cli, body=None, agent=None):
            if url in (meter.QWEN_CONSOLES["alibaba"]["dashboard"], meter.QWEN_CONSOLES["alibaba"]["usage"]):
                tried.append("alibaba")
                if url.endswith("api.json") or "api.json" in url:
                    return 200, json.dumps({"data": {"success": False,
                                                     "errorCode": "BailianGateway.Login.NotLogined"}})
                return 200, "<html>no token</html>"
            tried.append("qwen")
            if url == meter.QWEN_CONSOLES["qwen"]["session"]:
                return 200, json.dumps({"data": {"secToken": "tok"}})
            return 200, json.dumps(QWEN)
        with tempfile.TemporaryDirectory() as home:
            with self.env(home, key='{"token": "sk", "cookie": "a=1"}'), \
                    mock.patch.object(meter, "http_raw", side_effect=reply):
                result = meter.fetch_qwen()
        self.assertEqual(result["windows"][0]["used"], 8.0)
        self.assertIn("alibaba", tried)
        self.assertIn("qwen", tried)

    def test_fetch_console_login_expired(self):
        def reply(url, headers, cli, body=None, agent=None):
            if "info.json" in url:
                return 200, json.dumps({"data": {"secToken": "tok"}})
            return 200, json.dumps({"code": "200", "data": {"success": False,
                                                            "errorCode": "BailianGateway.Login.NotLogined"}})
        with tempfile.TemporaryDirectory() as home:
            with self.env(home, key='{"token": "sk", "cookie": "a=1"}'), \
                    mock.patch.object(meter, "http_raw", side_effect=reply):
                with self.assertRaises(meter.FetchError) as ctx:
                    meter.fetch_qwen()
        self.assertEqual(ctx.exception.code, "recookie")

    def test_fetch_gateway_refused(self):
        def reply(url, headers, cli, body=None, agent=None):
            if "info.json" in url:
                return 200, '<script>SEC_TOKEN:"t"</script>'
            return 200, json.dumps({"data": {"success": False, "errorCode": "BailianGateway.Team.NotAuthorised"}})
        with tempfile.TemporaryDirectory() as home:
            cred = json.dumps({"token": "sk", "cookie": "a=1", "baseUrl": meter.QWEN_CN_BASE_URL})
            with self.env(home, key=cred), mock.patch.object(meter, "http_raw", side_effect=reply):
                with self.assertRaises(meter.FetchError) as ctx:
                    meter.fetch_qwen()
        self.assertEqual(ctx.exception.code, "noquota")
        self.assertEqual(meter.error_text({"code": "noquota"}, EN.t),
                         "No individual Token Plan quota on this account")

    def test_empty_windows_never_hide_the_error(self):
        # qwen_window treats 0% as a reading, not a missing one
        self.assertEqual(meter.qwen_window("session", 0, None),
                         {"kind": "session", "used": 0.0, "resets_at": None})
        self.assertIsNone(meter.qwen_window("session", None, None))


    def test_alibaba_bar_shows_credit_quota(self):
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN,
                "alibaba": reading([{"kind": "session", "used": 9, "resets_at": NOW + 2640},
                                    {"kind": "weekly", "used": 17, "resets_at": NOW + 2 * 86400}])}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Alibaba 17% used 2d 0h")
        self.assertEqual(meter.bar_text(data, NOW, KO), "A  17% 사용 2d 0h")

    def test_alibaba_panel_detail(self):
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN,
                "alibaba": {"plan": "Token Plan", "fetched_at": NOW - 20, "windows": [
                    {"kind": "session", "used": 8, "resets_at": NOW + 2640}]}}
        detail = meter.ANSI.sub("", "\n".join(meter.panel_lines(data, NOW, "detail", False, 62, EN)))
        self.assertIn("Alibaba  Token Plan", detail)
        self.assertIn("5h", detail)
        self.assertIn("  8%", detail)


class Http(unittest.TestCase):
    """http_json against a local server: status mapping, and no redirect ever carries the token."""

    @classmethod
    def setUpClass(cls):
        cls.leaked = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/leak":
                    cls.leaked.append(self.headers.get("Authorization"))
                status, headers, body = {
                    "/ok": (200, {}, b'{"a": 1}'),
                    "/bad": (200, {}, b"<html>"),
                    "/401": (401, {}, b""),
                    "/429": (429, {"Retry-After": "900"}, b""),
                    "/429-short": (429, {"Retry-After": "10"}, b""),
                    "/302": (302, {"Location": f"http://127.0.0.1:{cls.port}/leak"}, b""),
                }.get(self.path, (404, {}, b""))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        return meter.http_json(f"http://127.0.0.1:{self.port}{path}", {"Authorization": "Bearer secret"}, "Codex")

    def error(self, path):
        with self.assertRaises(meter.FetchError) as ctx:
            self.get(path)
        return ctx.exception

    def test_ok(self):
        self.assertEqual(self.get("/ok"), {"a": 1})

    def test_status_mapping(self):
        self.assertEqual((self.error("/401").code, self.error("/401").params), ("expired", {"cli": "Codex"}))
        self.assertEqual(self.error("/bad").code, "format")
        self.assertEqual((self.error("/404").code, self.error("/404").params), ("http", {"status": 404}))

    def test_429_backs_off_at_least_five_minutes(self):
        self.assertEqual((self.error("/429").code, self.error("/429").retry_after), ("limited", 900))
        self.assertEqual(self.error("/429-short").retry_after, 300)

    def test_redirect_is_not_followed(self):
        err = self.error("/302")
        self.assertEqual((err.code, err.params), ("http", {"status": 302}))
        self.assertEqual(self.leaked, [])


class Connect(unittest.TestCase):
    """A host whose IPv6 route drops packets: every IPv6 connect hangs until its timeout."""

    def test_dead_ipv6_falls_back_to_ipv4_within_the_deadline(self):
        v6 = lambda ip: (meter.socket.AF_INET6, meter.socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0))
        v4 = lambda ip: (meter.socket.AF_INET, meter.socket.SOCK_STREAM, 6, "", (ip, 443))
        infos = [v6("2001:db8::1"), v6("2001:db8::2"), v4("192.0.2.1")]
        attempts = []

        class FakeSocket:
            def __init__(self, family, *_):
                self.family, self.timeout = family, None

            def settimeout(self, t):
                self.timeout = t

            def connect(self, addr):
                attempts.append((addr[0], self.timeout))
                if self.family == meter.socket.AF_INET6:
                    raise TimeoutError

            def close(self):
                pass

        with mock.patch.object(meter.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(meter.socket, "socket", FakeSocket):
            sock = meter.connect_any(("chatgpt.com", 443), 10)
        # families alternate, so IPv4 is the second try, not the third; each try is capped short
        self.assertEqual(attempts, [("2001:db8::1", meter.CONNECT_TIMEOUT), ("192.0.2.1", meter.CONNECT_TIMEOUT)])
        self.assertEqual((sock.family, sock.timeout), (meter.socket.AF_INET, 10))


class Cache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        for name, value in (("CACHE_DIR", d), ("CACHE", d / "usage.json"), ("LOCK", d / "fetch.lock")):
            patcher = mock.patch.object(meter, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetchers(self, **fns):
        defaults = {p: lambda: {"plan": "", "windows": []} for p in meter.PROVIDERS}
        defaults.update(fns)
        return mock.patch.dict(meter.FETCH, defaults)

    def test_failure_keeps_last_good_reading(self):
        good = [{"kind": "weekly", "used": 21, "resets_at": NOW}]
        meter.save({"claude": {"windows": good, "fetched_at": 1, "attempt_at": 1, "retry_at": 0}})

        def down():
            raise meter.FetchError("network")
        with self.fetchers(claude=down, codex=lambda: {"plan": "Plus", "windows": good}):
            data = meter.refresh(0)
        self.assertEqual(data["claude"]["windows"], good)
        self.assertEqual(data["claude"]["error"], {"code": "network"})
        self.assertEqual(data["codex"]["windows"], good)
        self.assertEqual(meter.load(), data)

    def test_attempt_is_recorded_before_the_network_call(self):
        seen = {}

        def spy():
            seen["attempt_at"] = json.loads(meter.CACHE.read_text())["claude"]["attempt_at"]
            return {"plan": "", "windows": []}
        start = time.time()
        with self.fetchers(claude=spy, codex=lambda: {"plan": "", "windows": []}):
            meter.refresh(0)
        self.assertGreaterEqual(seen["attempt_at"], start)

    def test_429_suppresses_the_next_fetch(self):
        calls = []

        def limited():
            calls.append(1)
            raise meter.FetchError("limited", 300)
        with self.fetchers(claude=limited, codex=lambda: {"plan": "", "windows": []}):
            data = meter.refresh(0)
            meter.refresh(0)
        self.assertGreaterEqual(data["claude"]["retry_at"], time.time() + 299)
        self.assertEqual(len(calls), 1)

    def test_hung_fetch_gives_up_at_the_deadline(self):
        with mock.patch.object(meter, "FETCH_DEADLINE", 0.2), \
                self.fetchers(claude=lambda: time.sleep(5), codex=lambda: {"plan": "", "windows": []}):
            start = time.time()
            data = meter.refresh(0)
        self.assertLess(time.time() - start, 2)
        self.assertEqual(data["claude"]["error"], {"code": "network"})

    def test_damaged_cache_is_ignored(self):
        for text in ("[]", '{"claude": "x", "codex": {"windows": {"used": 1}, "error": "old"}}', "{"):
            meter.CACHE.write_text(text)
            data = meter.load()
            self.assertEqual(meter.bar_text(data, NOW, EN), "Claude –  Codex –  Z.AI –  DeepSeek –  Alibaba –")
            meter.panel_lines(data, NOW, "detail", False, 62, EN)


class Rendering(unittest.TestCase):
    def test_bar_line(self):
        data = {"claude": reading([{"kind": "session", "used": 8, "resets_at": NOW + 3600},
                                   {"kind": "weekly", "used": 21, "resets_at": NOW + 3 * 86400 + 10 * 3600}]),
                "codex": reading([{"kind": "weekly", "used": 4, "resets_at": NOW + 4 * 86400 + 5 * 3600}]),
                "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Claude 21% used 3d 10h   Codex 4% used 4d 5h")
        self.assertEqual(meter.bar_text(data, NOW, KO), "\uec82  21% 사용 3d 10h   \uec81  4% 사용 4d 5h")

    def test_zai_bar_shows_token_quota(self):
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN,
                "zai": reading([{"kind": "session", "used": 37.5, "resets_at": None}]),
                "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Z.AI 38% used")

    def test_stale_reading_is_marked(self):
        data = {"claude": reading([{"kind": "weekly", "used": 21, "resets_at": NOW + 3600}],
                                  fetched_at=NOW - 3600),
                "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Claude ~21% used 1h 0m")

    def test_passed_reset_counts_as_zero(self):
        data = {"claude": reading([{"kind": "session", "used": 90, "resets_at": NOW - 1}]),
                "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Claude 0% used")

    def test_provider_view_shapes_a_reading_for_both_renderers(self):
        st = reading([{"kind": "session", "used": 8, "resets_at": NOW + 3600},
                      {"kind": "weekly", "used": 21, "resets_at": NOW + 3 * 86400}])
        v = meter.provider_view(st, NOW)
        self.assertEqual(v["headline"]["kind"], "weekly")  # the window that leads
        self.assertFalse(v["stale"])
        self.assertIsNone(v["balance"])

    def test_provider_view_marks_stale_and_balance_only_states(self):
        old = meter.provider_view(reading([{"kind": "weekly", "used": 21, "resets_at": None}],
                                          fetched_at=NOW - 3600), NOW)
        self.assertTrue(old["stale"])
        bal = meter.provider_view({"balance": {"amount": 12.5, "currency": "USD"},
                                   "fetched_at": NOW}, NOW)
        self.assertEqual(bal["windows"], [])
        self.assertIsNone(bal["headline"])
        self.assertEqual(bal["balance"]["amount"], 12.5)

    def test_provider_view_counts_a_passed_reset_as_started_over(self):
        v = meter.provider_view(reading([{"kind": "session", "used": 90, "resets_at": NOW - 1}]), NOW)
        self.assertEqual(v["windows"], [{"kind": "session", "used": 0, "resets_at": None}])
        self.assertEqual(v["headline"]["used"], 0)

    def test_valid_windows_drops_malformed_rows(self):
        st = {"windows": [{"kind": "session", "used": 42, "resets_at": NOW + 60}, "junk",
                          {"kind": "weekly", "used": "n/a"}, [1, 2], None]}
        self.assertEqual(meter.valid_windows(st), [{"kind": "session", "used": 42, "resets_at": NOW + 60}])

    def test_valid_windows_tolerates_missing_or_non_list_windows(self):
        self.assertEqual(meter.valid_windows({}), [])
        self.assertEqual(meter.valid_windows({"windows": "oops"}), [])

    def test_shown_uses_valid_rows_regardless_of_reset_times(self):
        # a provider whose every window already reset still counts as signed in
        data = {"claude": reading([{"kind": "session", "used": 90, "resets_at": NOW - 1}]),
                "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.shown(data), ["claude"])

    def test_cached_windows_survive_a_nologin_error(self):
        # refresh() merges a fresh nologin error into a state that still has cached
        # windows or a balance: those keep the provider visible
        data = {"claude": {"windows": [{"kind": "session", "used": 42, "resets_at": NOW + 60}],
                           "fetched_at": NOW, "error": {"code": "nologin"}},
                "deepseek": {"balance": {"amount": 12.5, "currency": "USD"},
                             "fetched_at": NOW, "error": {"code": "nologin"}},
                "codex": NO_LOGIN, "zai": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.shown(data), ["claude", "deepseek"])

    def test_provider_without_login_is_hidden(self):
        data = {"claude": reading([{"kind": "weekly", "used": 5, "resets_at": None}]),
                "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Claude 5% used")

    def test_provider_with_other_error_stays(self):
        data = {"codex": {"error": {"code": "network"}}, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(data, NOW, EN), "Claude –   Codex –")


    def test_bar_shows_deepseek_balance(self):
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN, "zai": NO_LOGIN, "alibaba": NO_LOGIN,
                "deepseek": {"windows": [], "fetched_at": NOW - 20, "balance": meter.parse_deepseek(DEEPSEEK)}}
        self.assertEqual(meter.bar_text(data, NOW, EN), "DeepSeek $19.39 left")
        self.assertEqual(meter.bar_text(data, NOW, KO), "D  $19.39 남음")

    def test_stale_balance_is_marked(self):
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN, "zai": NO_LOGIN, "alibaba": NO_LOGIN,
                "deepseek": {"windows": [], "fetched_at": NOW - 3600,
                             "balance": meter.parse_deepseek(DEEPSEEK)}}
        self.assertEqual(meter.bar_text(data, NOW, EN), "DeepSeek ~$19.39 left")

    def test_balance_currency_and_panel(self):
        self.assertEqual(meter.balance_text({"amount": 110.0, "currency": "CNY"}), "¥110.00")
        self.assertEqual(meter.balance_text({"amount": 5, "currency": "CHF"}), "CHF 5.00")
        data = {"claude": NO_LOGIN, "codex": NO_LOGIN, "zai": NO_LOGIN, "alibaba": NO_LOGIN,
                "deepseek": {"plan": "API", "windows": [], "fetched_at": NOW - 20,
                             "balance": {"amount": 19.39, "currency": "USD", "granted": 2.0,
                                         "topped_up": 17.39, "available": True}}}
        detail = meter.ANSI.sub("", "\n".join(meter.panel_lines(data, NOW, "detail", False, 62, EN)))
        self.assertIn("$19.39", detail)
        self.assertIn("topped up $17.39 · granted $2.00", detail)
        self.assertIn("Balance", detail)
        compact = meter.ANSI.sub("", "\n".join(meter.panel_lines(data, NOW, "compact", False, 62, EN)))
        self.assertIn("$19.39", compact)
        self.assertNotIn("Balance", compact)

    def test_left(self):
        self.assertEqual(meter.left(NOW + 59, NOW), "0m")
        self.assertEqual(meter.left(NOW + 2 * 3600 + 13 * 60, NOW), "2h 13m")
        self.assertEqual(meter.left(NOW + 86400 + 3600, NOW), "1d 1h")

    def test_auto_compacts_from_three_plans(self):
        pair = {"claude": reading([{"kind": "weekly", "used": 21, "resets_at": NOW + 3 * 86400 + 10 * 3600}]),
                "codex": reading([{"kind": "weekly", "used": 4, "resets_at": NOW + 4 * 86400}]),
                "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(pair, NOW, EN), "Claude 21% used 3d 10h   Codex 4% used 4d 0h")
        trio = dict(pair, zai=reading([{"kind": "session", "used": 37.5, "resets_at": NOW + 2 * 3600}]))
        self.assertEqual(meter.bar_text(trio, NOW, EN), "Claude 21% 3d  Codex 4% 4d  Z.AI 38% 2h")

    def test_bar_style_config(self):
        long = meter.View({"bar": "long"})
        self.assertIn(" used ", meter.bar_text(meter.demo_data(NOW), NOW, long))
        self.assertIn(" left", meter.bar_text(meter.demo_data(NOW), NOW, long))
        forced = meter.View({"bar": "compact"})
        one = {"claude": reading([{"kind": "session", "used": 8, "resets_at": NOW + 2 * 3600 + 13 * 60}]),
               "codex": NO_LOGIN, "zai": NO_LOGIN, "deepseek": NO_LOGIN, "alibaba": NO_LOGIN}
        self.assertEqual(meter.bar_text(one, NOW, forced), "Claude 8% 2h")

    def test_left_short(self):
        self.assertEqual(meter.left_short(NOW + 59, NOW), "0m")
        self.assertEqual(meter.left_short(NOW + 2 * 3600 + 59 * 60, NOW), "2h")
        self.assertEqual(meter.left_short(NOW + 3 * 86400 + 10 * 3600, NOW), "3d")

    def test_error_text(self):
        self.assertEqual(meter.error_text({"code": "http", "status": 500}, EN.t), "HTTP 500")
        self.assertEqual(meter.error_text({"code": "expired", "cli": "Codex"}, KO.t),
                         "로그인 만료 — Codex를 실행하면 갱신돼요")
        self.assertEqual(meter.error_text({"code": "from-the-future"}, EN.t), "Unexpected error: from-the-future")
        self.assertEqual(meter.error_text({"code": "expired"}, EN.t), "expired")

    def test_unknown_window_kind(self):
        self.assertEqual(meter.label({"kind": "monthly"}, EN.t), "monthly")

    def test_window_row_shapes_a_usage_row(self):
        w = {"kind": "session", "used": 80, "resets_at": NOW + 3 * 86400}
        line = meter.ANSI.sub("", meter.window_row(w, NOW, 62, EN.t))
        self.assertTrue(line.startswith("    " + meter.label(w, EN.t).ljust(14) + " "))  # label cell is 14 wide
        self.assertIn("━", line)  # a used window always paints at least one bar cell
        self.assertIn("80%", line)  # the percentage is the raw usage
        self.assertIn("3d", line)  # time left uses the day unit
        self.assertIn(EN.t["weekdays"][datetime.fromtimestamp(NOW + 3 * 86400).weekday()], line)
        self.assertNotIn(EN.t["today"], line)  # a reset on another day names its weekday

    def test_window_row_fill_tracks_usage(self):
        tiny = meter.window_row({"kind": "session", "used": 1, "resets_at": None}, NOW, 62, EN.t)
        more = meter.window_row({"kind": "session", "used": 60, "resets_at": None}, NOW, 62, EN.t)
        full = meter.window_row({"kind": "session", "used": 100, "resets_at": None}, NOW, 62, EN.t)
        self.assertIn("━", tiny)  # any usage paints at least one bar cell
        track_code = meter.fg("track", "━").split("━")[0]
        used_code = meter.fg(meter.sev(1), "━").split("━")[0]
        self.assertIn(used_code + "━", tiny)  # the painted cell is usage-coloured, not track
        self.assertIn(track_code + "━", more)  # a 60% window leaves unfilled track cells
        self.assertNotIn(track_code + "━", full)  # a full window fills the whole track
        self.assertIn("100%", full)

    def test_window_row_without_reset_stops_at_the_percentage(self):
        line = meter.ANSI.sub("", meter.window_row({"kind": "session", "used": 8, "resets_at": None},
                                                  NOW, 62, EN.t))
        self.assertTrue(line.rstrip().endswith("8%"))

    def test_windows_now_resets_at_the_exact_instant(self):
        v = meter.windows_now(reading([{"kind": "session", "used": 90, "resets_at": NOW}]), NOW)
        self.assertEqual(v, [{"kind": "session", "used": 0, "resets_at": None}])

    def test_ago_wording_by_distance(self):
        self.assertEqual(meter.ago(NOW - 5, NOW, EN.t), EN.t["now"])
        self.assertEqual(meter.ago(NOW - 30, NOW, EN.t), EN.t["s"].format(n=30))
        self.assertEqual(meter.ago(NOW - 7200, NOW, EN.t), EN.t["h"].format(n=2))

    def test_balance_of_rejects_a_non_numeric_amount(self):
        st = {"balance": {"amount": "12.5", "currency": "USD"}, "fetched_at": NOW}
        self.assertIsNone(meter.balance_of(st))
        self.assertIsNone(meter.provider_view(st, NOW)["balance"])

    def test_panel_fits_width(self):
        data = meter.demo_data(NOW)
        for view in (EN, KO):
            for line in meter.panel_lines(data, NOW, "detail", False, 62, view):
                self.assertLessEqual(meter.width(line), 62, meter.ANSI.sub("", line))


class Errors(unittest.TestCase):
    def test_badkey_text(self):
        self.assertEqual(meter.error_text({"code": "badkey"}, EN.t), "API key rejected — sign in again")


class Setup(unittest.TestCase):
    def test_shim_and_snippet_quote_awkward_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "it's \"odd\" \\ dir"
            with mock.patch.dict(os.environ, {"HERDR_PLUGIN_CONFIG_DIR": str(cfg)}):
                shim = meter.write_shim()
            self.assertTrue(os.access(shim, os.X_OK))
            self.assertEqual(subprocess.run(["/bin/sh", "-n", str(shim)]).returncode, 0)
            text = meter.snippet(shim)
            entry = next(line for line in text.splitlines() if "tab_bar_right" not in line and "command" in line)
            command = json.loads(entry.split("command = ", 1)[1].split(", interval_seconds", 1)[0])
            self.assertEqual(subprocess.run(["/bin/sh", "-c", f"printf %s {command}"],
                                            capture_output=True, text=True).stdout, str(shim))
        self.assertIn('command = "gtrias.plan-meter.open"', text)

    def test_config_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text("lang = 'ko'   # comment\nicons = \"nerd\"\n")
            with mock.patch.dict(os.environ, {"HERDR_PLUGIN_CONFIG_DIR": tmp}):
                self.assertEqual(meter.load_config(), {"lang": "ko", "icons": "nerd"})


class TokenRefresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = self.tmp.name
        creds = {"claudeAiOauth": {
            "accessToken": "old-access", "refreshToken": "good-refresh",
            "expiresAt": 1000, "refreshTokenExpiresAt": int((NOW + 86400) * 1000),
            "subscriptionType": "pro", "rateLimitTier": "default_claude_max_5x",
        }}
        (Path(self.cfg) / ".credentials.json").write_text(json.dumps(creds))

    def mock_token_response(self, response=None, status=None):
        resp = response or {"access_token": "new-access", "refresh_token": "new-refresh",
                            "expires_in": 28800, "refresh_token_expires_in": 604800}

        def handler(url, headers, cli):
            if "v1/oauth/token" in url:
                if status:
                    raise meter.FetchError("expired", cli="Claude Code")
                return resp
            return CLAUDE
        return handler

    def test_refresh_writes_new_tokens(self):
        oauth = {"accessToken": "old", "refreshToken": "good-refresh",
                 "expiresAt": 1000, "refreshTokenExpiresAt": int((NOW + 86400) * 1000)}
        with mock.patch.object(meter, "OPENER") as opener:
            resp = mock.MagicMock()
            resp.__enter__ = mock.MagicMock(return_value=resp)
            resp.__exit__ = mock.MagicMock(return_value=False)
            resp.read.return_value = json.dumps({
                "access_token": "new-access", "refresh_token": "new-refresh",
                "expires_in": 28800, "refresh_token_expires_in": 604800,
            }).encode()
            json.load = json.load  # keep real json.load
            opener.open.return_value = resp
            new = meter.claude_refresh(oauth, self.cfg)
        self.assertEqual(new["accessToken"], "new-access")
        self.assertEqual(new["refreshToken"], "new-refresh")
        saved = json.loads((Path(self.cfg) / ".credentials.json").read_text())
        self.assertEqual(saved["claudeAiOauth"]["accessToken"], "new-access")

    def test_no_refresh_token_raises_expired(self):
        oauth = {"accessToken": "old", "expiresAt": 1000}
        with self.assertRaises(meter.FetchError) as ctx:
            meter.claude_refresh(oauth, self.cfg)
        self.assertEqual(ctx.exception.code, "expired")

    def test_expired_refresh_token_raises_expired(self):
        oauth = {"accessToken": "old", "refreshToken": "rt",
                 "refreshTokenExpiresAt": int((time.time() - 100) * 1000)}
        with self.assertRaises(meter.FetchError) as ctx:
            meter.claude_refresh(oauth, self.cfg)
        self.assertEqual(ctx.exception.code, "expired")

    def test_fetch_claude_refreshes_expired_token(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.cfg}), \
                mock.patch.object(meter, "http_json", return_value=CLAUDE) as http, \
                mock.patch.object(meter, "claude_refresh", return_value={
                    "accessToken": "fresh", "subscriptionType": "pro",
                    "rateLimitTier": "default_claude_max_5x"}) as refresh:
            result = meter.fetch_claude()
        refresh.assert_called_once()
        http.assert_called_once()
        self.assertIn("Bearer fresh", http.call_args[0][1]["Authorization"])

    def test_fetch_claude_retries_on_401(self):
        calls = []

        def http_side_effect(url, headers, cli):
            calls.append(headers.get("Authorization"))
            if len(calls) == 1:
                raise meter.FetchError("expired", cli="Claude Code")
            return CLAUDE

        # make the token not expired so we hit the 401 retry path
        creds = json.loads((Path(self.cfg) / ".credentials.json").read_text())
        creds["claudeAiOauth"]["expiresAt"] = int((time.time() + 3600) * 1000)
        (Path(self.cfg) / ".credentials.json").write_text(json.dumps(creds))

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.cfg}), \
                mock.patch.object(meter, "http_json", side_effect=http_side_effect), \
                mock.patch.object(meter, "claude_refresh", return_value={
                    "accessToken": "refreshed", "subscriptionType": "pro",
                    "rateLimitTier": "default_claude_max_5x"}):
            result = meter.fetch_claude()
        self.assertEqual(len(calls), 2)
        self.assertIn("Bearer refreshed", calls[1])

    def test_401_retry_hits_the_same_usage_endpoint(self):
        calls = []
        creds = json.loads((Path(self.cfg) / ".credentials.json").read_text())
        creds["claudeAiOauth"]["expiresAt"] = int((time.time() + 3600) * 1000)
        (Path(self.cfg) / ".credentials.json").write_text(json.dumps(creds))

        def http_side_effect(url, headers, cli):
            calls.append(url)
            if len(calls) == 1:
                raise meter.FetchError("expired", cli="Claude Code")
            return CLAUDE

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.cfg}), \
                mock.patch.object(meter, "http_json", side_effect=http_side_effect), \
                mock.patch.object(meter, "claude_refresh", return_value={
                    "accessToken": "refreshed", "subscriptionType": "pro",
                    "rateLimitTier": "default_claude_max_5x"}):
            meter.fetch_claude()
        self.assertEqual(calls, [meter.CLAUDE_USAGE_URL, meter.CLAUDE_USAGE_URL])
        self.assertEqual(meter.CLAUDE_USAGE_URL, "https://api.anthropic.com/api/oauth/usage")


class EventHook(unittest.TestCase):
    def run_event(self, status):
        env = {"HERDR_PLUGIN_EVENT_JSON": f'{{"type": "pane.agent_status_changed", "agent_status": "{status}"}}'}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["meter.py", "event"]), \
                mock.patch.object(meter, "refresh") as refresh:
            meter.main()
        return refresh

    def test_turn_end_refreshes(self):
        for status in ("done", "idle", "blocked"):
            self.run_event(status).assert_called_once_with(meter.EVENT_MIN_AGE)

    def test_turn_start_does_not(self):
        self.run_event("working").assert_not_called()


if __name__ == "__main__":
    unittest.main()
