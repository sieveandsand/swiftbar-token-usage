"""Tests for swiftbar-token-usage.5m.py. Synthetic fixtures only: no network, no Keychain, no real Codex.

Run: python3 -m unittest discover -s tests
"""

import base64
import importlib.util
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIXTURES = os.path.join(HERE, "fixtures")
FAKE_CODEX = os.path.join(HERE, "fake_codex.py")

_spec = importlib.util.spec_from_file_location("swiftbar_token_usage", os.path.join(ROOT, "swiftbar-token-usage.5m.py"))
ai = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ai)

NOW = ai.parse_time("2026-11-27T08:00:00Z")
REAL_KEYCHAIN_READER = ai.read_claude_credentials
TOKEN = "sk-ant-oat01-SYNTHETIC-TEST-TOKEN-never-real"


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return json.load(fh)


def forbidden(*_args, **_kwargs):
    raise AssertionError("tests must not touch the network or the Keychain")


class Clock:
    def __init__(self, now=NOW):
        self.t = now
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class FakeHTTP:
    """Scripted responses for the Claude usage endpoint; records request headers."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        status, resp_headers, body = self.responses.pop(0)
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return status, resp_headers, body


def creds(expires_at=NOW + 3600, plan="pro"):
    return lambda: {"token": TOKEN, "expires_at": expires_at, "plan": plan}


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def plain(line):
    """A dropdown row with its ANSI color escapes removed."""
    return ANSI_RE.sub("", line)


def tint(color, dark=False):
    """The ANSI escape the dropdown uses for a `light,dark` color pair."""
    if color in ai.ANSI_SHADES:
        return "\x1b[38;5;%dm" % ai.ANSI_SHADES[color][1 if dark else 0]
    variants = color.split(",")
    return "\x1b[38;5;%dm" % ai.ansi256(variants[-1] if dark else variants[0])


class Isolated(unittest.TestCase):
    """Every test runs with live network and Keychain access patched to fail."""

    def setUp(self):
        for target in (mock.patch.object(urllib.request, "urlopen", forbidden),
                       mock.patch.object(urllib.request.OpenerDirector, "open", forbidden),
                       mock.patch.object(ai, "read_claude_credentials", forbidden),
                       mock.patch.object(ai, "spawn_worker", forbidden)):
            target.start()
            self.addCleanup(target.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OS_APPEARANCE", None)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cdir = os.path.join(self.tmp, "cache")


# --------------------------------------------------------------------------- parsing


class LabelAndTimeTests(Isolated):
    def test_window_labels_derive_from_duration(self):
        self.assertEqual(ai.window_names(300), ("5h", "5-hour"))
        self.assertEqual(ai.window_names(10080), ("wk", "Weekly"))
        self.assertEqual(ai.window_names(43200), ("30d", "30-day"))
        self.assertEqual(ai.window_names(1440), ("1d", "1-day"))
        self.assertEqual(ai.window_names(90), ("90m", "90-minute"))
        self.assertEqual(ai.window_names(None), ("?", "Window"))

    def test_parse_time_variants(self):
        base = ai.parse_time("2026-11-27T10:13:00Z")
        self.assertAlmostEqual(ai.parse_time("2026-11-27T10:13:00.123456789Z"), base + 0.123456789, 5)
        self.assertEqual(ai.parse_time("2026-11-27T02:13:00-08:00"), base)
        self.assertEqual(ai.parse_time("2026-11-27T10:13:00+0000"), base)
        self.assertEqual(ai.parse_time(1796367997), 1796367997)
        self.assertEqual(ai.parse_time(1796367997000), 1796367997)
        self.assertIsNone(ai.parse_time("soon"))
        self.assertIsNone(ai.parse_time(None))

    def test_retry_after(self):
        self.assertEqual(ai.parse_retry_after("120", NOW), 120)
        http_date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(NOW + 1800))
        self.assertAlmostEqual(ai.parse_retry_after(http_date, NOW), 1800, delta=1)
        self.assertIsNone(ai.parse_retry_after("garbage", NOW))
        self.assertIsNone(ai.parse_retry_after(None, NOW))


class CodexParserTests(Isolated):
    def test_weekly_only(self):
        plan, windows = ai.parse_codex_rate_limits(fixture("codex_weekly_only.json"))
        self.assertEqual(plan, "plus")
        self.assertEqual([(w["short"], w["used"], w["resets_at"]) for w in windows],
                         [("wk", 13, 1796367997)])

    def test_every_bucket_and_window_rendered_codex_first(self):
        plan, windows = ai.parse_codex_rate_limits(fixture("codex_multi_bucket.json"))
        self.assertEqual(plan, "pro")
        self.assertEqual([w["short"] for w in windows], ["5h", "wk", "Spark wk"])
        self.assertEqual([w["key"] for w in windows], ["codex:primary", "codex:secondary", "spark:primary"])

    def test_thirty_day_window_from_rate_limits_fallback(self):
        plan, windows = ai.parse_codex_rate_limits(fixture("codex_free_30d.json"))
        self.assertEqual(plan, "free")
        self.assertEqual([(w["short"], w["name"], w["minutes"]) for w in windows],
                         [("30d", "30-day", 43200)])

    def test_null_and_incomplete_windows_are_skipped(self):
        plan, windows = ai.parse_codex_rate_limits(fixture("codex_null_windows.json"))
        self.assertEqual((plan, windows), ("plus", []))
        self.assertEqual(ai.parse_codex_rate_limits({"rateLimits": None}), (None, []))
        self.assertEqual(ai.parse_codex_rate_limits({}), (None, []))
        with self.assertRaises(ValueError):
            ai.parse_codex_rate_limits(None)

    def test_session_fallback_picks_newest_windowed_observation(self):
        sessions = os.path.join(self.tmp, "sessions")
        shutil.copytree(os.path.join(FIXTURES, "codex-sessions"), sessions)
        older = os.path.join(sessions, "2026/11/20/rollout-2026-11-20T10-00-00-older.jsonl")
        newest = os.path.join(sessions, "2026/11/26/rollout-2026-11-26T09-00-00-newest.jsonl")
        os.utime(older, (NOW - 7 * 86400, NOW - 7 * 86400))
        os.utime(newest, (NOW - 86400, NOW - 86400))
        obs = ai.latest_codex_session_observation(sessions)
        self.assertEqual(obs["source"], "session")
        self.assertEqual(obs["plan"], "plus")
        self.assertEqual(obs["observed_at"], ai.parse_time("2026-11-26T09:30:00Z"))
        self.assertEqual([(w["short"], w["used"]) for w in obs["windows"]], [("wk", 61.0)])
        self.assertIsNone(ai.latest_codex_session_observation(os.path.join(self.tmp, "nope")))


class ClaudeParserTests(Isolated):
    def test_pro_five_hour_and_weekly(self):
        windows = ai.parse_claude_usage(fixture("claude_usage_pro.json"))
        self.assertEqual([(w["short"], w["used"]) for w in windows], [("5h", 42.0), ("wk", 18.0)])
        self.assertEqual(windows[1]["resets_at"], ai.parse_time("2026-12-01T17:00:00Z"))

    def test_model_scoped_limits(self):
        windows = ai.parse_claude_usage(fixture("claude_usage_model_scoped.json"))
        self.assertEqual([(w["short"], w["used"]) for w in windows],
                         [("5h", 12.0), ("wk", 30.0), ("wk Opus", 55.0), ("wk Fable", 91.0)])

    def test_missing_and_null_entries(self):
        windows = ai.parse_claude_usage(fixture("claude_usage_missing.json"))
        # five_hour null, seven_day without utilization -> oauth_apps fallback, junk skipped.
        self.assertEqual([(w["key"], w["used"]) for w in windows], [("seven_day", 7.0)])
        self.assertEqual(ai.parse_claude_usage({}), [])
        with self.assertRaises(ValueError):
            ai.parse_claude_usage([])


# --------------------------------------------------------------------------- Claude behavior


class ClaudeBehaviorTests(Isolated):
    def deps(self, clock, http, credentials=None):
        return ai.Deps(now=clock.now, sleep=clock.sleep, http_get=http,
                       read_claude_credentials=credentials or creds())

    def test_success_then_five_minute_floor(self):
        clock, http = Clock(), FakeHTTP((200, {}, fixture("claude_usage_pro.json")))
        st = {}
        self.assertTrue(ai.update_claude(st, self.deps(clock, http)))
        url, headers = http.calls[0]
        self.assertEqual(url, "https://api.anthropic.com/api/oauth/usage")
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["anthropic-beta"], "oauth-2025-04-20")
        self.assertEqual(st["data"]["source"], "live")
        self.assertEqual(st["data"]["plan"], "pro")
        # Within five minutes nothing is requested, even when forced.
        for elapsed in (60, 200, 269):
            clock.t = NOW + elapsed
            self.assertFalse(ai.update_claude(st, self.deps(clock, http), force=True))
        self.assertEqual(len(http.calls), 1)

    def test_early_worker_waits_out_the_floor(self):
        clock = Clock()
        http = FakeHTTP((200, {}, fixture("claude_usage_pro.json")),
                        (200, {}, fixture("claude_usage_pro.json")))
        st = {}
        ai.update_claude(st, self.deps(clock, http))
        clock.t = NOW + 290
        self.assertTrue(ai.update_claude(st, self.deps(clock, http)))
        self.assertEqual(clock.slept, [10])
        self.assertEqual(st["last_request"], NOW + 300)
        self.assertEqual(len(http.calls), 2)

    def test_429_honors_retry_after_and_keeps_cached_data(self):
        clock = Clock()
        http = FakeHTTP((200, {}, fixture("claude_usage_pro.json")),
                        (429, {"retry-after": "1800"}, b""))
        st = {}
        ai.update_claude(st, self.deps(clock, http))
        clock.t = NOW + 300
        ai.update_claude(st, self.deps(clock, http))
        self.assertEqual(st["backoff_until"], NOW + 300 + 1800)
        self.assertEqual(st["error"]["kind"], "rate_limited")
        self.assertEqual(st["data"]["observed_at"], NOW)  # last good reading kept
        # No request until Retry-After passes, even for a manual refresh.
        clock.t = NOW + 300 + 1700
        self.assertFalse(ai.update_claude(st, self.deps(clock, http), force=True))
        self.assertNotIn("claude", ai.due_providers({"codex": {}, "claude": st}, clock.t, force=True))
        self.assertEqual(len(http.calls), 2)
        out = ai.render({"claude": st, "codex": {}}, clock.t)
        self.assertIn("C 5h 42%*", out.splitlines()[0])
        self.assertIn("rate-limited (HTTP 429) · next try in 1m", out)
        self.assertIn("stale", out)

    def test_429_without_retry_after_backs_off_exponentially(self):
        clock = Clock()
        http = FakeHTTP(*[(429, {}, b"")] * 4)
        st, delays = {}, []
        for _ in range(4):
            ai.update_claude(st, self.deps(clock, http, creds(expires_at=NOW + 86400)))
            delays.append(st["backoff_until"] - clock.t)
            clock.t = st["backoff_until"]
        self.assertEqual(delays, [600, 1200, 2400, 3600])

    def test_short_retry_after_never_beats_the_floor(self):
        clock, http = Clock(), FakeHTTP((429, {"retry-after": "5"}, b""))
        st = {}
        ai.update_claude(st, self.deps(clock, http))
        self.assertEqual(st["backoff_until"], NOW + 300)

    def test_401_asks_for_reauth_without_refreshing(self):
        clock, http = Clock(), FakeHTTP((401, {}, b""))
        st = {}
        ai.update_claude(st, self.deps(clock, http))
        self.assertEqual(st["error"]["kind"], "auth")
        self.assertIn("Open Claude Code to sign in again", st["error"]["message"])
        self.assertEqual(st["backoff_until"], NOW + ai.CLAUDE_AUTH_RETRY)
        self.assertEqual(len(http.calls), 1)  # one GET, no token-refresh request
        out = ai.render({"claude": st, "codex": {}}, NOW)
        self.assertTrue(out.startswith("Cx …\n"))  # signed-out Claude is left out of the title

    def test_expired_token_is_not_sent(self):
        clock, http = Clock(), FakeHTTP()
        st = {}
        self.assertTrue(ai.update_claude(st, self.deps(clock, http, creds(expires_at=NOW - 1))))
        self.assertEqual(http.calls, [])
        self.assertNotIn("last_request", st)
        self.assertEqual(st["error"]["kind"], "auth")
        self.assertIn("expired", st["error"]["message"])

    def test_keychain_denial_backs_off_without_requests(self):
        def denied():
            raise ai.ClaudeCredentialError("keychain", "Keychain access denied or unavailable (security exit 51)")
        clock, http = Clock(), FakeHTTP()
        st = {}
        ai.update_claude(st, self.deps(clock, http, denied))
        self.assertEqual(st["backoff_until"], NOW + ai.KEYCHAIN_RETRY)
        self.assertEqual(http.calls, [])

    def test_token_never_persisted_or_rendered(self):
        clock, http = Clock(), FakeHTTP((200, {}, fixture("claude_usage_model_scoped.json")))
        state = ai.load_state(self.cdir)
        ai.update_claude(state["claude"], self.deps(clock, http))
        ai.save_state(self.cdir, state)
        with open(os.path.join(self.cdir, "state.json")) as fh:
            cached = fh.read()
        self.assertNotIn(TOKEN, cached)
        self.assertNotIn("Bearer", cached)
        self.assertNotIn(TOKEN, ai.render(state, NOW))

    def test_keychain_reader_parses_without_argv_secret(self):
        blob = json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "expiresAt": int(NOW * 1000),
                                             "subscriptionType": "pro"}}).encode()
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, blob + b"\n", b"")
        reader = REAL_KEYCHAIN_READER  # only ever given a fake `run` here
        cred = reader(fake_run)
        self.assertEqual(seen["argv"], ["/usr/bin/security", "find-generic-password",
                                        "-s", "Claude Code-credentials", "-w"])
        self.assertEqual(cred, {"token": TOKEN, "expires_at": NOW, "plan": "pro"})
        hex_run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, blob.hex().encode(), b"")
        self.assertEqual(reader(hex_run)["token"], TOKEN)
        missing = lambda argv, **kw: subprocess.CompletedProcess(argv, 44, b"", b"")
        with self.assertRaises(ai.ClaudeCredentialError) as ctx:
            reader(missing)
        self.assertEqual(ctx.exception.kind, "missing")
        mcp_only = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b'{"mcpOAuth": {}}', b"")
        with self.assertRaises(ai.ClaudeCredentialError):
            reader(mcp_only)


# --------------------------------------------------------------------------- Codex behavior


class CodexBehaviorTests(Isolated):
    def fake_env(self, mode, fixture_name="codex_weekly_only.json"):
        log = os.path.join(self.tmp, "fake.log")
        env = {"FAKE_CODEX_MODE": mode, "FAKE_CODEX_LOG": log,
               "FAKE_CODEX_FIXTURE": os.path.join(FIXTURES, fixture_name),
               "SWIFTBAR_TOKEN_USAGE_CODEX_BIN": FAKE_CODEX}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        return log

    def read_log(self, log):
        with open(log) as fh:
            return [json.loads(line) for line in fh]

    def assert_dead(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_sends_only_initialize_and_rate_limits_read(self):
        log = self.fake_env("ok")
        result = ai.run_codex_app_server(timeout=10)
        self.assertEqual(ai.parse_codex_rate_limits(result)[1][0]["used"], 13)
        entries = self.read_log(log)
        self.assertEqual(entries[0]["argv"], ["-s", "read-only", "-a", "never", "app-server"])
        self.assertEqual([e["method"] for e in entries[1:]], ["initialize", "account/rateLimits/read"])
        self.assertEqual(entries[2]["params"], {"excludeResetCreditDetails": True})
        self.assertEqual(entries[1]["params"]["clientInfo"]["name"], "swiftbar-token-usage")
        self.assert_dead(entries[0]["pid"])

    def test_child_terminated_after_answering(self):
        log = self.fake_env("linger")
        started = time.monotonic()
        ai.run_codex_app_server(timeout=10)
        self.assertLess(time.monotonic() - started, 5)
        self.assert_dead(self.read_log(log)[0]["pid"])

    def test_timeout_kills_hung_server(self):
        log = self.fake_env("hang")
        started = time.monotonic()
        with self.assertRaises(ai.CodexError) as ctx:
            ai.run_codex_app_server(timeout=1)
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(time.monotonic() - started, 5)
        self.assert_dead(self.read_log(log)[0]["pid"])

    def test_rpc_error_surfaces(self):
        self.fake_env("error")
        with self.assertRaises(ai.CodexError) as ctx:
            ai.run_codex_app_server(timeout=10)
        self.assertIn("not signed in", str(ctx.exception))

    def test_failure_falls_back_to_session_and_marks_stale(self):
        session_obs = {"observed_at": NOW - 3600, "plan": "plus", "source": "session",
                       "windows": [ai.make_window("codex:primary", "wk", "Weekly", 61.0, NOW + 86400, 10080)]}

        def failing():
            raise ai.CodexError("codex app-server timed out after 20s")
        deps = ai.Deps(now=lambda: NOW, run_codex=failing, codex_session_observation=lambda: session_obs)
        st = {}
        self.assertTrue(ai.update_codex(st, deps))
        self.assertEqual(st["data"]["source"], "session")
        self.assertTrue(ai.is_stale(st, NOW))
        out = ai.render({"claude": {}, "codex": st}, NOW)
        self.assertIn("Cx wk 61%*", out.splitlines()[0])
        self.assertIn("Updated 1h 0m ago · from local Codex session log · stale", out)
        self.assertIn("⚠ codex app-server timed out after 20s", out)

    def test_failure_keeps_newer_cached_live_reading(self):
        live = {"observed_at": NOW - 600, "plan": "plus", "source": "live",
                "windows": [ai.make_window("codex:primary", "wk", "Weekly", 70.0, NOW + 86400, 10080)]}
        old_session = dict(live, observed_at=NOW - 86400, source="session")

        def failing():
            raise ai.CodexError("boom")
        st = {"data": live}
        ai.update_codex(st, ai.Deps(now=lambda: NOW, run_codex=failing,
                                    codex_session_observation=lambda: old_session))
        self.assertIs(st["data"], live)
        self.assertTrue(ai.is_stale(st, NOW))

    def test_live_success_via_fake_server(self):
        self.fake_env("ok", "codex_multi_bucket.json")
        st = {}
        ai.update_codex(st, ai.Deps(now=lambda: NOW))
        self.assertNotIn("error", st)
        self.assertEqual([w["short"] for w in st["data"]["windows"]], ["5h", "wk", "Spark wk"])
        self.assertFalse(ai.update_codex(st, ai.Deps(now=lambda: NOW + 60)))  # not due yet


# --------------------------------------------------------------------------- rendering, cache, entry point


class RenderAndCacheTests(Isolated):
    def state(self):
        claude_windows = ai.parse_claude_usage(fixture("claude_usage_model_scoped.json"))
        _plan, codex_windows = ai.parse_codex_rate_limits(fixture("codex_weekly_only.json"))
        return {
            "claude": {"data": {"observed_at": NOW - 120, "plan": "pro", "source": "live",
                                "windows": claude_windows},
                       "last_attempt": NOW - 120, "last_request": NOW - 120},
            "codex": {"data": {"observed_at": NOW - 60, "plan": "plus", "source": "live",
                               "windows": codex_windows},
                      "last_attempt": NOW - 60},
        }

    def test_title_shows_tightest_window_per_provider(self):
        out = ai.render(self.state(), NOW)
        self.assertEqual(out.splitlines()[0], "C wk Fable 91% · Cx wk 13%")

    def test_dropdown_lists_every_window_with_countdown_and_reset_time(self):
        out = ai.render(self.state(), NOW)
        for name in ("5-hour session", "Weekly (all models)", "Weekly Opus", "Weekly Fable", "Weekly"):
            self.assertIn(name, out)
        reset = ai.parse_time("2026-11-27T11:00:00Z")
        self.assertIn("resets in 3h 0m · " + ai.fmt_clock(reset), out)
        self.assertIn("Claude · Pro | disabled=true", out.splitlines())
        self.assertIn("Codex · Plus | disabled=true", out.splitlines())
        self.assertIn("Open Claude usage page | href=https://claude.ai/settings/usage", out)
        self.assertIn("Open Codex usage page | href=https://chatgpt.com/settings/usage?tab=overview", out)
        self.assertIn("Updated 2m ago", out)
        self.assertIn("\n" + tint(ai.HIGH_COLOR) + " ", out)  # Fable at 91%
        self.assertNotIn("stale", out)

    def test_updated_lines_are_not_clickable(self):
        state = self.state()
        state["codex"]["data"]["source"] = "session"
        for now in (NOW, NOW + ai.STALE_AGE + 120):
            lines = ai.render(state, now).splitlines()
            updated = [l for l in lines if plain(l).startswith("Updated ")]
            self.assertEqual(len(updated), 2)
            for line in updated:
                params = line.split(" | ", 1)[1].split()
                self.assertIn("disabled=true", params)
                self.assertFalse([p for p in params if p.startswith(("href=", "bash=", "refresh="))])
            self.assertIn("Open Claude usage page | href=" + ai.CLAUDE_USAGE_PAGE, lines)
            self.assertIn("Open Codex usage page | href=" + ai.CODEX_USAGE_PAGE, lines)
            self.assertIn("Refresh now | refresh=true", lines)

    def test_provider_title_lines_are_not_clickable(self):
        lines = ai.render(self.state(), NOW).splitlines()
        for heading in ("Claude · Pro", "Codex · Plus"):
            [line] = [l for l in lines if l.split(" | ")[0] == heading]
            params = line.split(" | ", 1)[1].split()
            self.assertIn("disabled=true", params)
            self.assertFalse([p for p in params if p.startswith(("href=", "bash=", "refresh="))])
        self.assertIn("Open Claude usage page | href=" + ai.CLAUDE_USAGE_PAGE, lines)
        self.assertIn("Open Codex usage page | href=" + ai.CODEX_USAGE_PAGE, lines)
        self.assertIn("Refresh now | refresh=true", lines)

    def test_every_informational_row_above_the_actions_is_not_clickable(self):
        actions = {"Open Claude usage page": "href=" + ai.CLAUDE_USAGE_PAGE,
                   "Open Codex usage page": "href=" + ai.CODEX_USAGE_PAGE,
                   "Refresh now": "refresh=true"}
        empty = self.state()
        empty["claude"]["data"]["windows"] = []
        empty["codex"] = {"error": {"message": "boom"}, "backoff_until": NOW + 300}
        stale = self.state()
        stale["codex"]["data"]["source"] = "session"
        cases = [(self.state(), NOW, False), (stale, NOW + ai.STALE_AGE + 120, True),
                 (empty, NOW, True), ({"claude": {}, "codex": {}}, NOW, True)]
        for state, now, refreshing in cases:
            lines = ai.render(state, now, refreshing=refreshing).splitlines()
            first = min(i for i, l in enumerate(lines) if l.startswith("Open "))
            body = [l for l in lines[1:first] if l != "---"]
            self.assertTrue(body)
            for line in body:
                self.assertIn(" | ", line, line)
                params = line.split(" | ", 1)[1].split()
                self.assertIn("disabled=true", params, line)
                self.assertFalse([p for p in params if p.split("=")[0] in
                                  ("href", "bash", "refresh", "shell", "terminal")], line)
            self.assertEqual(lines[first:], ["%s | %s" % kv for kv in actions.items()])
            # SwiftBar 2.1.1 gives every `color=` row a menu action, so colors must be ANSI.
            self.assertFalse([l for l in lines[1:] if "color=" in l])
            if refreshing:
                self.assertTrue([l for l in body if plain(l).startswith("Refreshing")])

    def test_dropdown_colors_follow_the_appearance(self):
        for dark in (False, True):
            with mock.patch.dict(os.environ, {"OS_APPEARANCE": "Dark" if dark else "Light"}):
                lines = ai.render(self.state(), NOW).splitlines()
            [claude] = [l for l in lines if plain(l).startswith("5-hour session")]
            [codex] = [l for l in lines if plain(l).startswith("Weekly     ")]
            self.assertTrue(claude.startswith(tint(ai.CLAUDE_BAR_COLOR, dark)), claude)
            self.assertTrue(codex.startswith(tint(ai.CODEX_BAR_COLOR, dark)), codex)
            self.assertTrue(claude.endswith("ansi=true"))

    def test_ansi256_picks_the_nearest_palette_entry(self):
        self.assertEqual(ai.ansi256("#FF0000"), 196)
        self.assertEqual(ai.ansi256("#000000"), 16)
        self.assertEqual(ai.ansi256("#808080"), 244)

    def test_provider_shades_are_darkened_and_distinct(self):
        self.assertEqual(ai.ANSI_SHADES[ai.CLAUDE_BAR_COLOR], (136, 172))  # amber-orange
        self.assertEqual(ai.ANSI_SHADES[ai.CODEX_BAR_COLOR], (55, 98))  # purple
        warnings = {ai.ansi256(c) for c in (ai.HIGH_COLOR, ai.WARN_COLOR)}
        shades = set(ai.ANSI_SHADES[ai.CLAUDE_BAR_COLOR] + ai.ANSI_SHADES[ai.CODEX_BAR_COLOR])
        self.assertEqual(len(shades), 4)  # providers never share a shade
        self.assertFalse(shades & warnings)  # and never look like a warning

    def test_usage_bar_proportions(self):
        cells, full, empty = ai.BAR_CELLS, ai.BAR_FILLED, ai.BAR_EMPTY
        self.assertEqual(ai.usage_bar(0), empty * cells)
        self.assertEqual(ai.usage_bar(50), full * (cells // 2) + empty * (cells // 2))
        self.assertEqual(ai.usage_bar(13), full * 3 + empty * (cells - 3))
        self.assertEqual(ai.usage_bar(100), full * cells)
        self.assertEqual(ai.usage_bar(150), full * cells)  # clamped
        self.assertEqual(ai.usage_bar(-5), empty * cells)
        # A sliver of use is never empty; anything short of 100% is never full.
        self.assertEqual(ai.usage_bar(0.4).count(full), 1)
        self.assertEqual(ai.usage_bar(99.6).count(empty), 1)
        for used in (0, 0.4, 13, 50, 99.6, 100):
            self.assertEqual(len(ai.usage_bar(used)), cells)

    def bar_rows(self, out):
        return [line for line in out.splitlines() if ai.BAR_EMPTY in line or ai.BAR_FILLED * 2 in line]

    def test_three_window_bars_claude_orange_codex_purple(self):
        state = self.state()
        claude = ai.parse_claude_usage(fixture("claude_usage_pro.json"))
        state["claude"]["data"]["windows"] = claude
        out = ai.render(state, NOW)
        rows = self.bar_rows(out)
        self.assertEqual(len(rows), 3)
        for row, window in zip(rows[:2], claude):
            self.assertTrue(plain(row).startswith(window["name"]))
            self.assertIn(ai.usage_bar(window["used"]) + " " + "%4s used" % ai.fmt_pct(window["used"]), row)
            self.assertTrue(row.startswith(tint(ai.CLAUDE_BAR_COLOR)))
        self.assertTrue(plain(rows[2]).startswith("Weekly "))
        self.assertIn(ai.usage_bar(13) + "  13% used", rows[2])
        self.assertTrue(rows[2].startswith(tint(ai.CODEX_BAR_COLOR)))
        lines = out.splitlines()
        for row in rows:  # reset details sit directly under each bar
            detail = plain(lines[lines.index(row) + 1])
            self.assertRegex(detail, r"^ +resets in \S.* · \w{3} \w{3} \d+ \d+:\d\d [AP]M \| ")

    def test_every_returned_window_gets_a_bar(self):
        state = self.state()
        _plan, codex = ai.parse_codex_rate_limits(fixture("codex_multi_bucket.json"))
        state["codex"]["data"]["windows"] = codex
        now = 1795770000
        out = ai.render(state, now)
        rows = self.bar_rows(out)
        claude_rows = [plain(r) for r in rows if r.startswith(tint(ai.CLAUDE_BAR_COLOR))]
        codex_rows = [plain(r) for r in rows if r.startswith(tint(ai.CODEX_BAR_COLOR))]
        self.assertEqual(len(claude_rows), 4)  # 5h, weekly, Opus, Fable
        self.assertEqual([r.split(ai.BAR_FILLED)[0].rstrip() for r in codex_rows], ["5-hour", "Weekly", "Spark Weekly"])
        self.assertIn(ai.usage_bar(64) + "  64% used", codex_rows[2])
        self.assertIn("resets in " + ai.fmt_duration(1796200000 - now), out)

    def test_passed_reset_is_excluded_from_title(self):
        state = self.state()
        later = ai.parse_time("2026-11-27T11:30:00Z")  # after the Claude 5h reset
        state["claude"]["data"]["windows"] = state["claude"]["data"]["windows"][:1]
        out = ai.render(state, later)
        self.assertTrue(out.startswith("C – · "))
        self.assertIn("reset since this reading", out)

    def test_old_reading_is_stale(self):
        state = self.state()
        out = ai.render(state, NOW + ai.STALE_AGE + 120)
        self.assertIn("C wk Fable 91%* · Cx wk 13%*", out.splitlines()[0])

    def test_cache_is_owner_only(self):
        ai.save_state(self.cdir, self.state())
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.cdir, "state.json")).st_mode), 0o600)
        self.assertEqual(ai.load_state(self.cdir)["codex"]["last_attempt"], NOW - 60)
        os.chmod(self.cdir, 0o755)
        ai.save_state(self.cdir, self.state())
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)

    def test_foreground_spawns_worker_only_when_due(self):
        spawned = []
        out = ai.foreground(self.cdir, NOW, spawn=lambda due, force: spawned.append((due, force)))
        self.assertEqual(spawned, [(["codex", "claude"], False)])
        title = out.splitlines()[0]
        self.assertRegex(title, r"^\| image=[A-Za-z0-9+/=]+,[A-Za-z0-9+/=]+$")  # bar image title
        self.assertEqual([b["text"] for g in ai.title_spec(ai.load_state(self.cdir), NOW) for b in g["bars"]],
                         ["…", "…", "…"])
        self.assertIn("Refreshing…", out)
        ai.save_state(self.cdir, self.state())
        spawned.clear()
        out = ai.foreground(self.cdir, NOW, reason="MenuOpen", spawn=lambda *a: spawned.append(a))
        self.assertEqual(spawned, [])
        self.assertNotIn("Refreshing…", out)
        ai.foreground(self.cdir, NOW, reason="MenuAction", spawn=lambda *a: spawned.append(a))
        self.assertEqual(spawned, [(["codex"], True)])  # Claude still inside its 5-minute floor

    def test_worker_lock_prevents_overlap(self):
        fd = ai._try_lock(self.cdir)
        try:
            self.assertTrue(ai.fetch_in_progress(self.cdir))
            self.assertFalse(ai.run_worker(["codex"], deps=ai.Deps(run_codex=forbidden), cdir=self.cdir))
        finally:
            os.close(fd)
        self.assertFalse(ai.fetch_in_progress(self.cdir))

    def test_plugin_metadata(self):
        with open(os.path.join(ROOT, "swiftbar-token-usage.5m.py")) as fh:
            head = fh.read(800)
        self.assertTrue(head.startswith("#!/usr/bin/env python3\n"))
        self.assertIn("<swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>", head)
        self.assertTrue(os.access(os.path.join(ROOT, "swiftbar-token-usage.5m.py"), os.X_OK))

    def test_old_plugin_names_are_gone(self):
        old = re.compile(r"ai[-_ ]usage|swiftbar-usage", re.IGNORECASE)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "ai-usage.5m.py")))
        with open(os.path.join(ROOT, "swiftbar-token-usage.5m.py")) as fh:
            source = fh.read()
        self.assertIn("<xbar.title>SwiftBar Token Usage: Claude + Codex limits</xbar.title>",
                      source[:800])
        self.assertIsNone(old.search(source))
        unavailable = {"claude": {"error": {"at": NOW, "kind": "auth", "message": "x"}},
                       "codex": {"error": {"at": NOW, "kind": "codex", "message": "y"}}}
        for state in (self.state(), unavailable):
            out = ai.render(state, NOW, title=ai.menu_title(state, NOW))
            self.assertIsNone(old.search(out))
        self.assertEqual(ai.UNAVAILABLE_TITLE, "Token usage !")
        os.environ.pop("SWIFTBAR_TOKEN_USAGE_CACHE_DIR", None)
        self.assertEqual(ai.cache_dir(), os.path.expanduser("~/Library/Caches/swiftbar-token-usage"))
        with mock.patch.dict(os.environ, {"SWIFTBAR_TOKEN_USAGE_CODEX_BIN": ""}), \
                mock.patch.object(ai.shutil, "which", return_value=None), \
                self.assertRaises(ai.CodexError) as err:
            ai.codex_command()
        self.assertIn("SWIFTBAR_TOKEN_USAGE_CODEX_BIN", str(err.exception))


# --------------------------------------------------------------------------- menu-bar title image


def png_chunks(png):
    """[(type, data)] after checking the signature and every chunk CRC."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n", "bad PNG signature"
    chunks, pos = [], 8
    while pos < len(png):
        length, = struct.unpack(">I", png[pos:pos + 4])
        kind, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + length]
        crc, = struct.unpack(">I", png[pos + 8 + length:pos + 12 + length])
        assert crc == zlib.crc32(kind + data) & 0xFFFFFFFF, "bad CRC in %r" % kind
        chunks.append((kind, data))
        pos += 12 + length
    return chunks


def png_pixels(png):
    """Decode an 8-bit RGBA, filter-0 PNG (what the plugin writes) -> (w, h, rows of RGBA tuples)."""
    chunks = dict(png_chunks(png))
    width, height, depth, ctype, _c, _f, interlace = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert (depth, ctype, interlace) == (8, 6, 0)
    raw = zlib.decompress(b"".join(d for k, d in png_chunks(png) if k == b"IDAT"))
    stride = width * 4 + 1
    assert len(raw) == height * stride
    rows = []
    for y in range(height):
        line = raw[y * stride:(y + 1) * stride]
        assert line[0] == 0, "unexpected PNG filter"
        rows.append([tuple(line[1 + x * 4:5 + x * 4]) for x in range(width)])
    return width, height, rows


def rgb(color):
    return tuple(int(round(c)) for c in color)


class TitleTests(Isolated):
    state = RenderAndCacheTests.state

    def deps(self, clock, http):
        return ai.Deps(now=clock.now, sleep=clock.sleep, http_get=http,
                       read_claude_credentials=creds(), run_codex=forbidden)

    def groups(self, state=None, now=NOW):
        return ai.title_spec(state or self.state(), now)

    def bars(self, groups):
        return [(g["provider"], b["label"], b["used"], b["text"]) for g in groups for b in g["bars"]]

    # ----------------------------------------------------------------- what is shown

    def test_three_bars_claude_five_hour_and_weekly_codex_current(self):
        groups = self.groups()
        self.assertEqual(self.bars(groups), [("claude", "5h", 12.0, "12%"), ("claude", "wk", 30.0, "30%"),
                                             ("codex", "wk", 13.0, "13%")])
        self.assertEqual([(g["abbr"], g["color"]) for g in groups],
                         [("C", ai.CLAUDE_BAR_COLOR), ("Cx", ai.CODEX_BAR_COLOR)])
        self.assertEqual([g["stale"] for g in groups], [False, False])

    def test_codex_uses_tightest_window_of_main_bucket(self):
        state = self.state()
        _plan, state["codex"]["data"]["windows"] = ai.parse_codex_rate_limits(fixture("codex_multi_bucket.json"))
        self.assertEqual(self.bars(self.groups(state))[2], ("codex", "5h", 41.0, "41%"))  # not Spark's 64%
        state["codex"]["data"]["windows"] = [w for w in state["codex"]["data"]["windows"]
                                             if w["key"].startswith("spark:")]
        self.assertEqual(self.bars(self.groups(state))[2], ("codex", "wk", 64.0, "64%"))
        _plan, state["codex"]["data"]["windows"] = ai.parse_codex_rate_limits(fixture("codex_free_30d.json"))
        self.assertEqual(self.bars(self.groups(state))[2][1], "30d")

    def test_placeholders_and_stale_marker(self):
        empty = {"claude": {}, "codex": {}}
        self.assertEqual([b[3] for b in self.bars(self.groups(empty))], ["…", "…", "…"])
        later = ai.parse_time("2026-11-27T11:30:00Z")  # Claude's 5h window has reset since the reading
        bars = self.bars(self.groups(now=later))
        self.assertEqual(bars[0], ("claude", "5h", None, "–"))
        self.assertEqual(bars[1][3], "30%")
        stale = self.groups(now=NOW + ai.STALE_AGE + 120)
        self.assertEqual([g["stale"] for g in stale], [True, True])
        width_fresh, _ = ai.title_layout(self.groups())
        width_stale, items = ai.title_layout(stale)
        self.assertEqual([i["text"] for i in items if i["kind"] == "label"], ["C 5h", "wk", "*", "Cx wk", "*"])
        self.assertGreater(width_stale, width_fresh)

    def test_every_title_character_has_a_glyph(self):
        texts = ["%d%%" % n for n in range(0, 101)] + ["–", "…", "*", "C", "Cx"]
        texts += [ai.window_names(m)[0] for m in (15, 60, 300, 1440, 10080, 43200, None)]
        for text in texts:
            for char in text:
                self.assertIn(ai._GLYPH_ALIASES.get(char, char), ai._GLYPHS, (text, char))
        width, height, rows = ai.text_mask("100%", ai.TITLE_PCT_CAP * ai.TITLE_SCALE)
        self.assertLessEqual(width, ai.TITLE_BAR_W * ai.TITLE_SCALE)  # fits a bar
        self.assertTrue(any(c > 0.99 for row in rows for c in row))

    # ----------------------------------------------------------------- provider visibility

    CODEX_MISSING = {"at": NOW, "kind": "codex", "message": "Codex CLI not found"}
    CLAUDE_SIGNED_OUT = {"at": NOW, "kind": "auth", "message": "Open Claude Code to sign in again."}

    def test_claude_only_hides_unavailable_codex(self):
        state = self.state()
        state["codex"] = {"error": dict(self.CODEX_MISSING), "last_attempt": NOW}
        groups = self.groups(state)
        self.assertEqual(self.bars(groups), [("claude", "5h", 12.0, "12%"), ("claude", "wk", 30.0, "30%")])
        self.assertEqual([(g["abbr"], g["color"], g["stale"]) for g in groups],
                         [("C", ai.CLAUDE_BAR_COLOR, False)])
        _width, items = ai.title_layout(groups)
        self.assertEqual([i["text"] for i in items if i["kind"] == "label"], ["C 5h", "wk"])
        self.assertTrue(ai.menu_title(state, NOW).startswith("| image="))
        out = ai.render(state, NOW)
        self.assertEqual(out.splitlines()[0], "C wk Fable 91%")
        self.assertIn("⚠ Codex CLI not found", out)  # the dropdown still says why

    def test_codex_only_hides_unavailable_claude(self):
        state = self.state()
        state["claude"] = {"error": dict(self.CLAUDE_SIGNED_OUT), "last_attempt": NOW}
        groups = self.groups(state)
        self.assertEqual(self.bars(groups), [("codex", "wk", 13.0, "13%")])
        self.assertEqual([(g["abbr"], g["color"]) for g in groups], [("Cx", ai.CODEX_BAR_COLOR)])
        _width, items = ai.title_layout(groups)
        self.assertEqual([i["text"] for i in items if i["kind"] == "label"], ["Cx wk"])
        out = ai.render(state, NOW, title=ai.menu_title(state, NOW))
        self.assertTrue(out.startswith("| image="))
        self.assertEqual(ai.text_title(state, NOW), "Cx wk 13%")
        self.assertIn("⚠ Open Claude Code to sign in again.", out)

    def test_both_unavailable_shows_text_error_title(self):
        state = {"claude": {"error": dict(self.CLAUDE_SIGNED_OUT)},
                 "codex": {"error": dict(self.CODEX_MISSING)}}
        self.assertEqual(self.groups(state), [])
        self.assertEqual(ai.menu_title(state, NOW, self.cdir), ai.UNAVAILABLE_TITLE)
        self.assertEqual(ai.text_title(state, NOW), ai.UNAVAILABLE_TITLE)
        self.assertFalse(os.path.exists(os.path.join(self.cdir, ai.TITLE_CACHE)))
        out = ai.render(state, NOW, title=ai.menu_title(state, NOW))
        lines = out.splitlines()
        self.assertEqual(lines[:2], [ai.UNAVAILABLE_TITLE, "---"])
        self.assertNotIn("image=", out)
        self.assertIn("⚠ Open Claude Code to sign in again.", out)
        self.assertIn("⚠ Codex CLI not found", out)
        self.assertIn("Refresh now | refresh=true", out)

    def test_initial_loading_keeps_placeholders_for_both(self):
        state = {"claude": {}, "codex": {}}
        self.assertEqual(self.bars(self.groups(state)),
                         [("claude", "5h", None, "…"), ("claude", "wk", None, "…"), ("codex", "", None, "…")])
        self.assertEqual(ai.text_title(state, NOW), "C … · Cx …")
        state["codex"] = {"error": dict(self.CODEX_MISSING)}  # one unavailable, the other still loading
        self.assertEqual([b[3] for b in self.bars(self.groups(state))], ["…", "…"])
        self.assertEqual(ai.text_title(state, NOW), "C …")

    def test_reset_window_keeps_dash_and_provider_visible(self):
        state = self.state()
        state["codex"] = {"error": dict(self.CODEX_MISSING)}
        later = ai.parse_time("2026-11-27T11:30:00Z")  # after Claude's 5h reset
        self.assertEqual(self.bars(self.groups(state, later)),
                         [("claude", "5h", None, "–"), ("claude", "wk", 30.0, "30%")])
        state["claude"]["data"]["windows"] = state["claude"]["data"]["windows"][:1]  # only the 5h window
        self.assertEqual(ai.text_title(state, later), "C –")
        state["claude"]["data"]["windows"] = []  # a reading with no windows is still a reading
        self.assertEqual([b[3] for b in self.bars(self.groups(state))], ["–", "–"])

    def test_stale_cached_reading_stays_visible_during_errors(self):
        state = self.state()
        state["claude"]["error"] = {"at": NOW, "kind": "network", "message": "Network error (timeout)"}
        state["codex"]["error"] = {"at": NOW, "kind": "codex", "message": "app-server timed out"}
        groups = self.groups(state)
        self.assertEqual(self.bars(groups), [("claude", "5h", 12.0, "12%"), ("claude", "wk", 30.0, "30%"),
                                             ("codex", "wk", 13.0, "13%")])
        self.assertEqual([g["stale"] for g in groups], [True, True])
        _width, items = ai.title_layout(groups)
        self.assertEqual([i["text"] for i in items if i["kind"] == "label"], ["C 5h", "wk", "*", "Cx wk", "*"])
        self.assertEqual(ai.text_title(state, NOW), "C wk Fable 91%* · Cx wk 13%*")
        state["codex"]["data"]["source"] = "session"  # the session-log fallback keeps Codex shown too
        self.assertEqual([g["provider"] for g in self.groups(state)], ["claude", "codex"])

    # ----------------------------------------------------------------- colors

    def test_palettes_use_provider_colors_and_legible_ink(self):
        for color, light, dark in ((ai.CLAUDE_BAR_COLOR, "#D9661F", "#FF9F5A"),
                                   (ai.CODEX_BAR_COLOR, "#7B3FE4", "#B78CFF")):
            self.assertEqual(ai.title_palette(color, "light")["fill"], ai._hex_rgb(light))
            self.assertEqual(ai.title_palette(color, "dark")["fill"], ai._hex_rgb(dark))
            for appearance in ("light", "dark"):
                pal = ai.title_palette(color, appearance)
                self.assertGreaterEqual(ai.contrast(pal["ink_fill"], pal["fill"]), 4.5, (color, appearance))
                self.assertGreaterEqual(ai.contrast(pal["ink_track"], pal["track"]), 4.5, (color, appearance))
                self.assertGreater(ai.contrast(pal["fill"], pal["track"]), 1.8, (color, appearance))

    # ----------------------------------------------------------------- the image

    def test_png_structure(self):
        groups = self.groups()
        width, _items = ai.title_layout(groups)
        for appearance in ("light", "dark"):
            png = ai.title_png(groups, appearance)
            chunks = png_chunks(png)
            self.assertEqual([k for k, _ in chunks], [b"IHDR", b"pHYs", b"IDAT", b"IEND"])
            self.assertEqual(struct.unpack(">IIBBBBB", chunks[0][1]),
                             (width, ai.TITLE_HEIGHT * 2, 8, 6, 0, 0, 0))  # 8-bit RGBA
            self.assertEqual(struct.unpack(">IIB", chunks[1][1]), (5669, 5669, 1))  # 144 DPI: 2x Retina
            self.assertEqual(chunks[3][1], b"")
            w, h, rows = png_pixels(png)
            self.assertEqual(rows[0][0][3], 0)  # transparent background
        self.assertNotEqual(ai.title_png(groups, "light"), ai.title_png(groups, "dark"))

    def bar_items(self, groups):
        return [i for i in ai.title_layout(groups)[1] if i["kind"] == "bar"]

    def bar_geometry(self, bar):
        """Pixel rows of the bar, its cells, and where its percentage text sits."""
        s = ai.TITLE_SCALE
        top = int(round((ai.TITLE_HEIGHT - ai.TITLE_BAR_H) * s / 2.0))
        bottom = top + int(round(ai.TITLE_BAR_H * s))
        cells = ai.bar_cells(bar["x"], bar["bar"]["used"])
        mw, mh, mrows = ai.text_mask(bar["bar"]["text"], ai.TITLE_PCT_CAP * s)
        tx = int(round(cells[0][0] + (cells[-1][1] - cells[0][0] - mw) / 2.0))
        ty = int(round(top + (bottom - top - mh) / 2.0))

        def text_at(x, y):
            return mrows[y - ty][x - tx] if 0 <= y - ty < mh and 0 <= x - tx < mw else 0.0
        return top, bottom, cells, text_at

    def test_title_cells_match_the_dropdown_proportions(self):
        for used in (None, -5, 0, 0.4, 13, 50, 87, 99.6, 100, 150):
            filled = ai.filled_cells(used, ai.TITLE_CELLS)
            # Same rounding as the dropdown's 20-cell bar, at half the cells.
            self.assertEqual(filled, ai.usage_bar(used or 0, ai.TITLE_CELLS).count(ai.BAR_FILLED), used)
        self.assertEqual(ai.filled_cells(0.4, ai.TITLE_CELLS), 1)  # a sliver of use stays visible
        self.assertEqual(ai.filled_cells(99.6, ai.TITLE_CELLS), ai.TITLE_CELLS - 1)  # never full short of 100%
        cells = ai.bar_cells(10, 50)
        self.assertEqual(len(cells), ai.TITLE_CELLS)
        self.assertEqual([c[2] for c in cells], [True] * 5 + [False] * 5)
        self.assertEqual(cells[-1][1] - cells[0][0], ai.TITLE_BAR_W * ai.TITLE_SCALE)
        for (_a0, a1, _f), (b0, _b1, _g) in zip(cells, cells[1:]):
            self.assertEqual(b0 - a1, ai.TITLE_CELL_GAP_PX)  # discrete cells, not one continuous fill

    def test_bar_is_square_block_cells_filled_by_percentage(self):
        state = self.state()
        for used in (0, 0.4, 13, 50, 87, 99.6, 100):
            state["claude"]["data"]["windows"][0]["used"] = used
            groups = self.groups(state)
            bar = self.bar_items(groups)[0]
            top, bottom, cells, text_at = self.bar_geometry(bar)
            for appearance in ("light", "dark"):
                pal = ai.title_palette(ai.CLAUDE_BAR_COLOR, appearance)
                _w, _h, rows = png_pixels(ai.title_png(groups, appearance))
                counts = {True: 0, False: 0}
                for x0, x1, filled in cells:
                    want = rgb(pal["fill"] if filled else pal["track"])
                    counts[filled] += 1
                    for y in range(top, bottom):
                        for x in range(x0, x1):
                            if text_at(x, y) > 0:
                                continue  # under the percentage text
                            # Every cell pixel is solid, corners included: square edges, no outline.
                            self.assertEqual(rows[y][x], want + (255,), (used, appearance, x, y))
                    for x in range(x0, x1):  # nothing above or below the cell
                        self.assertEqual(rows[top - 1][x][3], 0)
                        self.assertEqual(rows[bottom][x][3], 0)
                for (_a0, a1, _f), (b0, _b1, _g) in zip(cells, cells[1:]):
                    for x in range(a1, b0):  # the gap between cells is clear away from the text
                        for y in range(top, bottom):
                            if text_at(x, y) == 0:
                                self.assertEqual(rows[y][x][3], 0, (used, x, y))
                self.assertEqual(counts[True], ai.filled_cells(used, ai.TITLE_CELLS))
                if used == 0:
                    self.assertEqual(counts[True], 0)
                elif used == 100:
                    self.assertEqual(counts[False], 0)
                else:
                    self.assertTrue(counts[True] and counts[False], used)

    def test_percentage_is_drawn_over_the_bar_in_contrasting_ink(self):
        state = self.state()
        state["claude"]["data"]["windows"][0]["used"] = 50
        groups = self.groups(state)
        bar = self.bar_items(groups)[0]
        self.assertEqual(bar["bar"]["text"], "50%")
        top, bottom, cells, text_at = self.bar_geometry(bar)
        for appearance in ("light", "dark"):
            pal = ai.title_palette(ai.CLAUDE_BAR_COLOR, appearance)
            _w, _h, rows = png_pixels(ai.title_png(groups, appearance))
            on_fill = on_track = 0
            for x0, x1, filled in cells:
                for y in range(top, bottom):
                    for x in range(x0, x1):
                        if text_at(x, y) < 1:
                            continue
                        self.assertEqual(rows[y][x], rgb(pal["ink_fill" if filled else "ink_track"]) + (255,))
                        if filled:
                            on_fill += 1
                        else:
                            on_track += 1
            self.assertGreater(on_fill, 20, appearance)  # the text straddles the fill edge
            self.assertGreater(on_track, 20, appearance)
        codex = ai.title_palette(ai.CODEX_BAR_COLOR, "light")  # white on purple, dark on its pale track
        self.assertEqual((codex["ink_fill"], codex["ink_track"]), (ai.TITLE_INK_LIGHT, ai.TITLE_INK_DARK))
        claude = ai.title_palette(ai.CLAUDE_BAR_COLOR, "dark")  # dark on light orange, white on deep track
        self.assertEqual((claude["ink_fill"], claude["ink_track"]), (ai.TITLE_INK_DARK, ai.TITLE_INK_LIGHT))

    def test_bars_use_provider_colors(self):
        groups = self.groups()
        for appearance in ("light", "dark"):
            _w, _h, rows = png_pixels(ai.title_png(groups, appearance))
            for bar, color in zip(self.bar_items(groups), (ai.CLAUDE_BAR_COLOR,) * 2 + (ai.CODEX_BAR_COLOR,)):
                top, _bottom, cells, _text_at = self.bar_geometry(bar)
                corner = rows[top][cells[0][0]]  # the square top-left corner of the first, filled cell
                self.assertEqual(corner, rgb(ai.title_palette(color, appearance)["fill"]) + (255,))

    def test_image_line_carries_light_then_dark(self):
        groups = self.groups()
        line = ai.title_image_line(groups)
        self.assertRegex(line, ai._TITLE_LINE_RE)
        light, dark = line[len("| image="):].split(",")
        self.assertEqual(base64.b64decode(light), ai.title_png(groups, "light"))
        self.assertEqual(base64.b64decode(dark), ai.title_png(groups, "dark"))

    # ----------------------------------------------------------------- fallback

    def test_text_fallback_when_drawing_fails(self):
        state = self.state()
        with mock.patch.object(ai, "title_png", side_effect=RuntimeError("boom")):
            self.assertEqual(ai.menu_title(state, NOW, self.cdir), "C wk Fable 91% · Cx wk 13%")
            stale = ai.menu_title(state, NOW + ai.STALE_AGE + 120, self.cdir)
            self.assertEqual(stale, "C wk Fable 91%* · Cx wk 13%*")
            out = ai.foreground(self.cdir, NOW, spawn=lambda *a: None)
        self.assertTrue(out.startswith("C … · Cx …\n"))
        self.assertFalse(os.path.exists(os.path.join(self.cdir, ai.TITLE_CACHE)))

    def test_dropdown_unchanged_under_image_title(self):
        state = self.state()
        text_out = ai.render(state, NOW)
        image_out = ai.render(state, NOW, title=ai.menu_title(state, NOW))
        self.assertEqual(text_out.splitlines()[1:], image_out.splitlines()[1:])
        self.assertTrue(image_out.startswith("| image="))

    # ----------------------------------------------------------------- cache

    def title_cache(self):
        with open(os.path.join(self.cdir, ai.TITLE_CACHE)) as fh:
            return fh.read()

    def test_title_cache_is_owner_only_reused_and_keyed(self):
        state = self.state()
        line = ai.menu_title(state, NOW, self.cdir)
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.cdir, ai.TITLE_CACHE)).st_mode), 0o600)
        self.assertEqual(set(json.loads(self.title_cache())), {"key", "line"})
        self.assertEqual(sorted(os.listdir(self.cdir)), [ai.TITLE_CACHE])  # no temp files left behind
        with mock.patch.object(ai, "title_png", forbidden):
            self.assertEqual(ai.menu_title(state, NOW, self.cdir), line)  # cache hit: nothing drawn
        state["codex"]["data"]["windows"][0]["used"] = 14
        changed = ai.menu_title(state, NOW, self.cdir)
        self.assertNotEqual(changed, line)
        self.assertIn(changed, self.title_cache())

    def test_tampered_or_corrupt_title_cache_is_redrawn(self):
        state = self.state()
        line = ai.menu_title(state, NOW, self.cdir)
        key = json.loads(self.title_cache())["key"]
        path = os.path.join(self.cdir, ai.TITLE_CACHE)
        for bad in (json.dumps({"key": key, "line": "| image=AAAA,AAAA bash=/bin/rm"}),
                    json.dumps({"key": key, "line": "Pwned | href=https://example.com"}),
                    json.dumps(["not", "a", "dict"]), "{not json"):
            with open(path, "w") as fh:
                fh.write(bad)
            self.assertEqual(ai.menu_title(state, NOW, self.cdir), line)
            self.assertEqual(json.loads(self.title_cache())["line"], line)

    def test_unwritable_cache_still_shows_image(self):
        blocker = os.path.join(self.tmp, "file")
        with open(blocker, "w") as fh:
            fh.write("x")
        line = ai.menu_title(self.state(), NOW, os.path.join(blocker, "cache"))
        self.assertTrue(line.startswith("| image="))

    def test_title_cache_holds_no_credentials(self):
        clock, http = Clock(), FakeHTTP((200, {}, fixture("claude_usage_model_scoped.json")))
        state = ai.load_state(self.cdir)
        ai.update_claude(state["claude"], self.deps(clock, http))
        line = ai.menu_title(state, NOW, self.cdir)
        cached = self.title_cache()
        for secret in (TOKEN, "Bearer"):
            self.assertNotIn(secret, cached)
            self.assertNotIn(secret, line)
        for encoded in line[len("| image="):].split(","):
            self.assertNotIn(TOKEN.encode(), base64.b64decode(encoded))

    def test_worker_predraws_title_before_notifying(self):
        order = []
        with mock.patch.dict(os.environ, {"SWIFTBAR_TOKEN_USAGE_CACHE_DIR": self.cdir}), \
                mock.patch.object(ai, "run_worker", lambda *a, **k: ai.save_state(self.cdir, self.state()) or True), \
                mock.patch.object(ai, "notify_swiftbar", lambda: order.append(
                    os.path.exists(os.path.join(self.cdir, ai.TITLE_CACHE)))):
            self.assertEqual(ai.main(["swiftbar-token-usage.5m.py", "--fetch"]), 0)
        self.assertEqual(order, [True])
        with mock.patch.object(ai, "title_png", forbidden):  # the next foreground run is a cache hit
            out = ai.foreground(self.cdir, time.time(), spawn=lambda *a: None)
        self.assertTrue(out.startswith("| image="))


if __name__ == "__main__":
    unittest.main()
