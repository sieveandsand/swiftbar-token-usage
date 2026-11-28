#!/usr/bin/env python3
# <xbar.title>SwiftBar Token Usage: Claude + Codex limits</xbar.title>
# <xbar.version>v1.2.0</xbar.version>
# <xbar.desc>Battery-style menu-bar bars for Claude and Codex usage limits, with every window (5-hour, weekly, model-scoped, ...) and reset times in the menu.</xbar.desc>
# <xbar.dependencies>python3,codex,claude</xbar.dependencies>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
"""SwiftBar plugin that shows Claude and Codex usage limits.

Foreground runs (every 5 minutes and on menu open) only render the cached
state, so the menu never waits on the network. When a reading is due, the
foreground starts a detached worker (`--fetch`) that updates the cache and asks
SwiftBar to re-render.

* Codex: `codex -s read-only -a never app-server`, sending only `initialize`
  and `account/rateLimits/read`. If that fails, the newest `rate_limits`
  observation in the local Codex session logs is shown, marked stale.
* Claude: `GET https://api.anthropic.com/api/oauth/usage` with Claude Code's
  OAuth token, read (never written or refreshed) from the macOS Keychain item
  `Claude Code-credentials`. At most one request every 5 minutes; 429 backs
  off (honoring Retry-After); 401/403 asks you to sign in again in Claude Code.

Only non-secret usage data is cached, in ~/Library/Caches/swiftbar-token-usage
(owner-only permissions). Python 3.9+ standard library only.
"""

from __future__ import annotations

import base64
import email.utils
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

VERSION = "1.2.0"

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_USAGE_PAGE = "https://claude.ai/settings/usage"
CODEX_USAGE_PAGE = "https://chatgpt.com/settings/usage?tab=overview"
KEYCHAIN_SERVICE = "Claude Code-credentials"
SECURITY_BIN = "/usr/bin/security"

CLAUDE_MIN_INTERVAL = 300  # hard floor between Claude usage requests (seconds)
CLAUDE_GRACE = 30  # a worker may start this early and wait out the remainder
CLAUDE_BACKOFF_BASE = 600  # first 429 without Retry-After
CLAUDE_BACKOFF_MAX = 3600
CLAUDE_RETRY_AFTER_MAX = 86400
CLAUDE_AUTH_RETRY = 900  # after 401/403
KEYCHAIN_RETRY = 3600  # after a denied/failed Keychain read (avoids repeated prompts)
CODEX_MIN_INTERVAL = 240
CODEX_TIMEOUT = 20
HTTP_TIMEOUT = 20
STALE_AGE = 900  # a live reading older than this is shown as stale

EXTRA_PATH = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")
HIGH_COLOR, WARN_COLOR, DIM_COLOR = "#FF3B30", "#FF9500", "#8E8E93"
# Usage-bar colors as SwiftBar "light,dark" pairs: Claude orange, Codex purple.
CLAUDE_BAR_COLOR = "#D9661F,#FF9F5A"
CODEX_BAR_COLOR = "#7B3FE4,#B78CFF"
BAR_CELLS = 20
BAR_FILLED, BAR_EMPTY = "\u2588", "\u2591"  # full block / light shade

PROVIDERS = (
    ("claude", "Claude", "C", CLAUDE_USAGE_PAGE, CLAUDE_BAR_COLOR),
    ("codex", "Codex", "Cx", CODEX_USAGE_PAGE, CODEX_BAR_COLOR),
)


# --------------------------------------------------------------------------- helpers


def to_float(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_time(value):
    """Epoch seconds/milliseconds or an ISO-8601 string -> epoch seconds (float) or None."""
    number = to_float(value)
    if number is not None:
        return number / 1000.0 if number > 1e11 else number
    if not isinstance(value, str):
        return None
    match = _ISO_RE.match(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, frac, tz = match.groups()
    try:
        moment = datetime(int(year), int(month), int(day), int(hour), int(minute),
                          int(second or 0), tzinfo=timezone.utc)
    except ValueError:
        return None
    ts = moment.timestamp() + (float("0." + frac) if frac else 0.0)
    if tz and tz != "Z":
        digits = tz[1:].replace(":", "")
        offset = int(digits[:2]) * 3600 + int(digits[2:]) * 60
        ts -= offset if tz[0] == "+" else -offset
    return ts


def window_names(minutes):
    """(short, long) label for a window length in minutes."""
    mins = to_float(minutes)
    if mins is None or mins <= 0:
        return "?", "Window"
    mins = int(mins)
    if mins == 10080:
        return "wk", "Weekly"
    if mins % 1440 == 0:
        return "%dd" % (mins // 1440), "%d-day" % (mins // 1440)
    if mins % 60 == 0:
        return "%dh" % (mins // 60), "%d-hour" % (mins // 60)
    return "%dm" % mins, "%d-minute" % mins


def make_window(key, short, name, used, resets_at, minutes=None):
    return {"key": key, "short": short, "name": name, "used": used,
            "resets_at": resets_at, "minutes": minutes}


def set_error(st, now, kind, message):
    st["error"] = {"at": now, "kind": kind, "message": message}


# --------------------------------------------------------------------------- Codex parsing

CODEX_CAMEL = {"used": "usedPercent", "mins": "windowDurationMins", "resets": "resetsAt",
               "name": "limitName", "plan": "planType"}
CODEX_SNAKE = {"used": "used_percent", "mins": "window_minutes", "resets": "resets_at",
               "name": "limit_name", "plan": "plan_type"}


def _codex_snapshot_windows(limit_id, snap, fields):
    out = []
    if not isinstance(snap, dict):
        return out
    limit_id = limit_id or "codex"
    prefix = snap.get(fields["name"]) or ("" if limit_id == "codex" else limit_id)
    for slot in ("primary", "secondary"):
        window = snap.get(slot)
        if not isinstance(window, dict):
            continue
        used = to_float(window.get(fields["used"]))
        if used is None:
            continue
        mins = to_float(window.get(fields["mins"]))
        short, name = window_names(mins)
        if prefix:
            short, name = "%s %s" % (prefix, short), "%s %s" % (prefix, name)
        out.append(make_window("%s:%s" % (limit_id, slot), short, name, used,
                               parse_time(window.get(fields["resets"])),
                               int(mins) if mins else None))
    return out


def _codex_buckets(buckets, fields):
    plan, windows = None, []
    for limit_id in sorted(buckets, key=lambda k: (k != "codex", k)):
        snap = buckets[limit_id]
        if isinstance(snap, dict):
            plan = plan or snap.get(fields["plan"])
        windows += _codex_snapshot_windows(limit_id, snap, fields)
    return plan, windows


def parse_codex_rate_limits(result):
    """Normalize an `account/rateLimits/read` result -> (plan, windows).

    Every window of every bucket in `rateLimitsByLimitId` is returned; the
    single-bucket `rateLimits` view is the fallback. Labels come from
    `windowDurationMins`, so 5-hour, weekly, 30-day, ... all render.
    """
    if not isinstance(result, dict):
        raise ValueError("unexpected account/rateLimits/read result")
    plan, windows = None, []
    buckets = result.get("rateLimitsByLimitId")
    if isinstance(buckets, dict) and buckets:
        plan, windows = _codex_buckets(buckets, CODEX_CAMEL)
    if not windows:
        snap = result.get("rateLimits")
        if isinstance(snap, dict):
            plan2, windows = _codex_buckets({snap.get("limitId") or "codex": snap}, CODEX_CAMEL)
            plan = plan or plan2
    return plan, windows


def parse_codex_session_rate_limits(rate_limits):
    """Normalize one `rate_limits` object from a Codex rollout log -> (plan, windows)."""
    if not isinstance(rate_limits, dict):
        return None, []
    limit_id = rate_limits.get("limit_id") or "codex"
    return rate_limits.get("plan_type"), _codex_snapshot_windows(limit_id, rate_limits, CODEX_SNAKE)


def codex_sessions_dir():
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(home, "sessions")


def latest_codex_session_observation(sessions_dir, max_files=30):
    """Newest `rate_limits` event that carries at least one window, from rollout logs."""
    files = []
    for root, _dirs, names in os.walk(sessions_dir):
        for name in names:
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                path = os.path.join(root, name)
                try:
                    files.append((os.path.getmtime(path), path))
                except OSError:
                    pass
    files.sort(reverse=True)
    for mtime, path in files[:max_files]:
        found = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    payload = record.get("payload") if isinstance(record, dict) else None
                    if not isinstance(payload, dict):
                        continue
                    plan, windows = parse_codex_session_rate_limits(payload.get("rate_limits"))
                    if windows:
                        found = {"observed_at": parse_time(record.get("timestamp")) or mtime,
                                 "plan": plan, "windows": windows, "source": "session"}
        except OSError:
            continue
        if found:
            return found
    return None


# --------------------------------------------------------------------------- Claude parsing


def _pretty(text):
    return " ".join(part.capitalize() for part in str(text).split("_") if part)


def parse_claude_usage(payload):
    """Normalize an `api/oauth/usage` response -> list of windows.

    Renders `five_hour`, `seven_day` (falling back to `seven_day_oauth_apps`),
    every other `seven_day_*` entry, and `limits[]` entries of kind
    `weekly_scoped`. Null or malformed entries are skipped.
    """
    if not isinstance(payload, dict):
        raise ValueError("unexpected Claude usage response")
    windows, seen = [], set()

    def add(key, short, name, entry, used_keys=("utilization",)):
        if not isinstance(entry, dict):
            return
        used = None
        for used_key in used_keys:
            used = to_float(entry.get(used_key))
            if used is not None:
                break
        if used is None or short.lower() in seen:
            return
        seen.add(short.lower())
        windows.append(make_window(key, short, name, used, parse_time(entry.get("resets_at"))))

    add("five_hour", "5h", "5-hour session", payload.get("five_hour"))
    weekly = payload.get("seven_day")
    if not isinstance(weekly, dict) or to_float(weekly.get("utilization")) is None:
        weekly = payload.get("seven_day_oauth_apps")
    add("seven_day", "wk", "Weekly (all models)", weekly)
    for key in sorted(payload):
        if key.startswith("seven_day_") and key != "seven_day_oauth_apps":
            label = _pretty(key[len("seven_day_"):])
            add(key, "wk " + label, "Weekly " + label, payload[key])
    limits = payload.get("limits")
    if isinstance(limits, list):
        for index, item in enumerate(limits):
            if not isinstance(item, dict) or item.get("kind") != "weekly_scoped":
                continue
            scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            label = str(model.get("display_name") or model.get("name")
                        or scope.get("display_name") or "#%d" % (index + 1))
            add("limits:" + label, "wk " + label, "Weekly " + label, item,
                ("percent", "utilization"))
    return windows


def parse_retry_after(value, now):
    """Retry-After header (delta-seconds or HTTP-date) -> seconds from now, or None."""
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        return float(text)
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, moment.timestamp() - now)


# --------------------------------------------------------------------------- Claude fetching


class ClaudeCredentialError(Exception):
    def __init__(self, kind, message):
        Exception.__init__(self, message)
        self.kind = kind


def read_claude_credentials(run=subprocess.run):
    """Read Claude Code's OAuth login from the Keychain, read-only.

    The secret only travels over the `security` stdout pipe into this process;
    it is never placed in argv, logged, cached, refreshed, or written back.
    """
    try:
        proc = run([SECURITY_BIN, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ClaudeCredentialError("keychain", "Keychain read failed (%s)" % type(exc).__name__)
    if proc.returncode == 44:
        raise ClaudeCredentialError(
            "missing", "No Claude Code login in the Keychain. Run `claude` and sign in.")
    if proc.returncode != 0:
        raise ClaudeCredentialError(
            "keychain", "Keychain access denied or unavailable (security exit %d)" % proc.returncode)
    raw = proc.stdout.decode("utf-8", "replace").strip()
    if raw and not raw.startswith("{") and re.fullmatch(r"(?:[0-9a-fA-F]{2})+", raw):
        raw = bytes.fromhex(raw).decode("utf-8", "replace").strip()
    try:
        blob = json.loads(raw)
    except ValueError:
        blob = None
    oauth = blob.get("claudeAiOauth") if isinstance(blob, dict) else None
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    if not isinstance(token, str) or not token:
        raise ClaudeCredentialError(
            "missing", "No Claude.ai login in Claude Code's Keychain item. Run `claude` and sign in.")
    plan = oauth.get("subscriptionType")
    return {"token": token, "expires_at": parse_time(oauth.get("expiresAt")),
            "plan": plan if isinstance(plan, str) else None}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib would forward the Authorization header."""

    def redirect_request(self, *args, **kwargs):
        return None


def http_get(url, headers, timeout=HTTP_TIMEOUT):
    """GET -> (status, lower-cased headers, body). Network failures raise OSError."""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(request, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
        exc.close()
        return exc.code, hdrs, b""


def update_claude(st, deps, force=False):
    """Refresh Claude state in place. Returns True when the state changed."""
    now = deps.now()
    if now < (st.get("backoff_until") or 0):
        if not force or st.get("backoff_reason") == "rate_limited":
            return False
    if not force and now - (st.get("last_attempt") or 0) < CLAUDE_MIN_INTERVAL - CLAUDE_GRACE:
        return False
    wait = CLAUDE_MIN_INTERVAL - (now - (st.get("last_request") or 0))
    if wait > CLAUDE_GRACE:
        return False
    if wait > 0:
        deps.sleep(wait)
        now = deps.now()
    st["last_attempt"] = now
    try:
        cred = deps.read_claude_credentials()
    except ClaudeCredentialError as exc:
        set_error(st, now, exc.kind, str(exc))
        if exc.kind == "keychain":
            st["backoff_until"], st["backoff_reason"] = now + KEYCHAIN_RETRY, "keychain"
        return True
    if cred.get("plan"):
        st["plan"] = cred["plan"]
    expires_at = cred.get("expires_at")
    if expires_at is not None and expires_at <= now:
        set_error(st, now, "auth", "Claude Code login expired. Open Claude Code to sign in again.")
        return True
    headers = {
        "Authorization": "Bearer " + cred["token"],
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": "swiftbar-token-usage/" + VERSION,
    }
    cred = None
    st["last_request"] = now
    try:
        status, resp_headers, body = deps.http_get(CLAUDE_USAGE_URL, headers)
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None)
        set_error(st, now, "network", "Network error (%s)" % (reason or type(exc).__name__))
        return True
    finally:
        headers = None
    if status == 200:
        try:
            windows = parse_claude_usage(json.loads(body.decode("utf-8")))
        except ValueError:
            set_error(st, now, "parse", "Unexpected response from the Claude usage endpoint")
            return True
        st["data"] = {"observed_at": now, "plan": st.get("plan"), "windows": windows, "source": "live"}
        for key in ("error", "backoff_until", "backoff_reason", "backoff_count"):
            st.pop(key, None)
    elif status == 429:
        count = int(st.get("backoff_count") or 0) + 1
        retry_after = parse_retry_after(resp_headers.get("retry-after"), now)
        if retry_after is not None:
            delay = min(retry_after, CLAUDE_RETRY_AFTER_MAX)
        else:
            delay = min(CLAUDE_BACKOFF_BASE * 2 ** (count - 1), CLAUDE_BACKOFF_MAX)
        st["backoff_count"] = count
        st["backoff_until"] = now + max(delay, CLAUDE_MIN_INTERVAL)
        st["backoff_reason"] = "rate_limited"
        set_error(st, now, "rate_limited", "Claude usage check rate-limited (HTTP 429)")
    elif status in (401, 403):
        st["backoff_until"], st["backoff_reason"] = now + CLAUDE_AUTH_RETRY, "auth"
        set_error(st, now, "auth",
                  "Claude rejected the login (HTTP %d). Open Claude Code to sign in again." % status)
    else:
        set_error(st, now, "http", "Claude usage endpoint returned HTTP %d" % status)
    return True


# --------------------------------------------------------------------------- Codex fetching


class CodexError(Exception):
    pass


def search_path():
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for extra in EXTRA_PATH:
        extra = os.path.expanduser(extra)
        if extra not in parts:
            parts.append(extra)
    return os.pathsep.join(parts)


def codex_command():
    exe = os.environ.get("SWIFTBAR_TOKEN_USAGE_CODEX_BIN") or shutil.which("codex", path=search_path())
    if not exe:
        raise CodexError("codex CLI not found (set SWIFTBAR_TOKEN_USAGE_CODEX_BIN)")
    return [exe, "-s", "read-only", "-a", "never", "app-server"]


class _LineReader:
    def __init__(self, stream, timeout):
        self.fd = stream.fileno()
        self.buf = b""
        self.timeout = timeout
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.fd, selectors.EVENT_READ)

    def readline(self, deadline):
        while b"\n" not in self.buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexError("codex app-server timed out after %ss" % self.timeout)
            if not self.selector.select(remaining):
                continue
            chunk = os.read(self.fd, 65536)
            if not chunk:
                raise CodexError("codex app-server exited without answering")
            self.buf += chunk
            if len(self.buf) > 8_000_000:
                raise CodexError("codex app-server sent an oversized message")
        line, _, self.buf = self.buf.partition(b"\n")
        return line.decode("utf-8", "replace")


def _codex_send(proc, message):
    try:
        proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()
    except OSError:
        raise CodexError("codex app-server exited early")


def _codex_await(reader, want_id, deadline):
    while True:
        line = reader.readline(deadline)
        try:
            message = json.loads(line)
        except ValueError:
            continue
        # Skip notifications and server->client requests; only our response matters.
        if not isinstance(message, dict) or message.get("id") != want_id or "method" in message:
            continue
        if "error" in message:
            error = message["error"]
            text = error.get("message") if isinstance(error, dict) else error
            raise CodexError("codex app-server error: %s" % str(text)[:160])
        return message.get("result")


def _codex_stop(proc):
    for stream in (proc.stdin, proc.stdout):
        try:
            stream.close()
        except OSError:
            pass
    # The child is unreaped here, so its pid (= process group id) cannot be reused yet.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            continue


def run_codex_app_server(cmd=None, timeout=CODEX_TIMEOUT):
    """Ask the official Codex CLI for rate limits; returns the raw result object."""
    cmd = cmd or codex_command()
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=dict(os.environ, PATH=search_path()),
                                start_new_session=True)
    except OSError as exc:
        raise CodexError("could not start codex (%s)" % (exc.strerror or type(exc).__name__))
    try:
        reader = _LineReader(proc.stdout, timeout)
        _codex_send(proc, {"id": 1, "method": "initialize", "params": {"clientInfo": {
            "name": "swiftbar-token-usage", "title": "SwiftBar Token Usage plugin", "version": VERSION}}})
        _codex_await(reader, 1, deadline)
        _codex_send(proc, {"id": 2, "method": "account/rateLimits/read",
                           "params": {"excludeResetCreditDetails": True}})
        return _codex_await(reader, 2, deadline)
    finally:
        _codex_stop(proc)


def update_codex(st, deps, force=False):
    """Refresh Codex state in place. Returns True when the state changed."""
    now = deps.now()
    if not force and now - (st.get("last_attempt") or 0) < CODEX_MIN_INTERVAL:
        return False
    st["last_attempt"] = now
    try:
        plan, windows = parse_codex_rate_limits(deps.run_codex())
    except (CodexError, ValueError, OSError) as exc:
        set_error(st, now, "codex", str(exc) or type(exc).__name__)
        try:
            fallback = deps.codex_session_observation()
        except OSError:
            fallback = None
        cached = st.get("data") or {}
        if fallback and (fallback.get("observed_at") or 0) > (cached.get("observed_at") or 0):
            st["data"] = fallback
        return True
    st["data"] = {"observed_at": deps.now(), "plan": plan, "windows": windows, "source": "live"}
    st.pop("error", None)
    return True


# --------------------------------------------------------------------------- state & worker


class Deps:
    """Side-effecting operations, injectable for tests."""

    def __init__(self, **overrides):
        self.now = time.time
        self.sleep = time.sleep
        self.read_claude_credentials = read_claude_credentials
        self.http_get = http_get
        self.run_codex = run_codex_app_server
        self.codex_session_observation = lambda: latest_codex_session_observation(codex_sessions_dir())
        self.__dict__.update(overrides)


def cache_dir():
    return os.environ.get("SWIFTBAR_TOKEN_USAGE_CACHE_DIR") or os.path.expanduser("~/Library/Caches/swiftbar-token-usage")


def ensure_private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def load_state(cdir):
    try:
        with open(os.path.join(cdir, "state.json"), "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    for name, _title, _abbr, _page, _color in PROVIDERS:
        if not isinstance(state.get(name), dict):
            state[name] = {}
    return state


def save_state(cdir, state):
    ensure_private_dir(cdir)
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=cdir)  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, os.path.join(cdir, "state.json"))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _try_lock(cdir):
    ensure_private_dir(cdir)
    fd = os.open(os.path.join(cdir, "fetch.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def fetch_in_progress(cdir):
    fd = _try_lock(cdir)
    if fd is None:
        return True
    os.close(fd)
    return False


def run_worker(providers, force=False, deps=None, cdir=None):
    """Fetch due providers under an exclusive lock. Returns True if state changed."""
    deps = deps or Deps()
    cdir = cdir or cache_dir()
    fd = _try_lock(cdir)
    if fd is None:
        return False
    try:
        changed = False
        for name, update in (("codex", update_codex), ("claude", update_claude)):
            if name in providers:
                state = load_state(cdir)
                if update(state[name], deps, force):
                    save_state(cdir, state)
                    changed = True
        return changed
    finally:
        os.close(fd)


def due_providers(state, now, force=False):
    due = []
    codex = state["codex"]
    if force or now - (codex.get("last_attempt") or 0) >= CODEX_MIN_INTERVAL:
        due.append("codex")
    claude = state["claude"]
    backing_off = now < (claude.get("backoff_until") or 0) and (
        not force or claude.get("backoff_reason") == "rate_limited")
    recent = now - (claude.get("last_attempt") or 0) < CLAUDE_MIN_INTERVAL - CLAUDE_GRACE
    if not backing_off and (force or not recent) and \
            now - (claude.get("last_request") or 0) >= CLAUDE_MIN_INTERVAL - CLAUDE_GRACE:
        due.append("claude")
    return due


def spawn_worker(providers, force=False):
    args = [sys.executable, os.path.abspath(__file__), "--fetch"]
    for name in providers:
        args += ["--provider", name]
    if force:
        args.append("--force")
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def notify_swiftbar():
    """Ask SwiftBar to re-run this plugin so the fresh cache is shown."""
    plugin_path = os.environ.get("SWIFTBAR_PLUGIN_PATH")
    if not plugin_path:
        return
    name = os.path.basename(plugin_path).split(".")[0]
    try:
        subprocess.run(["/usr/bin/open", "-g", "swiftbar://refreshplugin?name=" + urllib.parse.quote(name)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


# --------------------------------------------------------------------------- rendering


def fmt_duration(seconds):
    seconds = int(max(0, seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return "%dd %dh" % (days, hours)
    if hours:
        return "%dh %dm" % (hours, minutes)
    if minutes:
        return "%dm" % minutes
    return "<1m"


def fmt_age(seconds):
    return "just now" if seconds < 60 else fmt_duration(seconds) + " ago"


def fmt_clock(ts):
    moment = datetime.fromtimestamp(ts)
    return "%s %d %s" % (moment.strftime("%a %b"), moment.day, moment.strftime("%I:%M %p").lstrip("0"))


def fmt_pct(used):
    return "%d%%" % round(used)


def clean(text):
    return " ".join(str(text).replace("|", "/").split())


def current_windows(data, now):
    """Windows whose reset time has not passed (a passed reset means the value is outdated)."""
    return [w for w in (data or {}).get("windows") or []
            if w.get("resets_at") is None or w["resets_at"] > now]


def is_stale(st, now):
    data = st.get("data")
    if not data:
        return False
    observed = data.get("observed_at") or 0
    if data.get("source") != "live":
        return True
    error = st.get("error")
    if error and (error.get("at") or 0) >= observed:
        return True
    return now - observed > STALE_AGE


def is_unavailable(st):
    """An error with no reading to show, e.g. a missing CLI or login: the
    provider is left out of the title and its error stays in the dropdown."""
    return bool(st.get("error")) and not st.get("data")


UNAVAILABLE_TITLE = "Token usage !"  # every provider unavailable: still a menu to open


def title_part(abbr, st, now):
    data = st.get("data")
    windows = current_windows(data, now)
    if not windows:
        return abbr + (" –" if data else " …")
    top = max(windows, key=lambda w: w["used"])
    return "%s %s %s%s" % (abbr, top["short"], fmt_pct(top["used"]), "*" if is_stale(st, now) else "")


def usage_bar(used, cells=BAR_CELLS):
    """Fixed-width bar: filled blocks for the share used, light shade for the rest.

    Only 0% is empty and only 100% (or more) is full, so a sliver of usage or
    a nearly exhausted window never reads as the opposite extreme.
    """
    filled = filled_cells(used, cells)
    return BAR_FILLED * filled + BAR_EMPTY * (cells - filled)


def filled_cells(used, cells):
    """How many of `cells` a bar fills for `used` percent (None counts as 0).
    Only 0% is empty and only 100% (or more) is full."""
    if used is None:
        return 0
    used = max(0.0, min(100.0, float(used)))
    filled = int(round(used / 100.0 * cells))
    if used > 0:
        filled = max(1, filled)
    if used < 100:
        filled = min(cells - 1, filled)
    return filled


def _window_rows(window, width, now, bar_color):
    """Two rows per window: the labelled bar in the provider color, then reset details."""
    resets = window.get("resets_at")
    if resets is None:
        tail = "reset time unknown"
    elif resets <= now:
        tail = "reset since this reading"
    else:
        tail = "resets in %s · %s" % (fmt_duration(resets - now), fmt_clock(resets))
    bar = "%-*s %s %4s used | font=Menlo size=12 trim=false color=%s" % (
        width, clean(window["name"]), usage_bar(window["used"]), fmt_pct(window["used"]), bar_color)
    params = "font=Menlo size=12 trim=false"
    if resets is None or resets > now:
        if window["used"] >= 90:
            params += " color=" + HIGH_COLOR
        elif window["used"] >= 75:
            params += " color=" + WARN_COLOR
    return [bar, "%-*s %s | %s" % (width, "", tail, params)]


# --------------------------------------------------------------------------- menu-bar title image
#
# SwiftBar text parameters cannot draw text over a bar, so the always-visible
# title is a PNG: one block bar per window with its percentage drawn on top.
# Each bar is a compact version of the dropdown's `█`/`░` bar: square cells,
# filled in the provider color for the share used and a pale (light) or deep
# (dark) tint for the rest. It is passed as `image=<light>,<dark>`; SwiftBar picks the variant that
# matches the menu bar and re-applies it when the appearance changes. The PNG
# is drawn here with a small stroke font (standard library only) at 2x and is
# tagged 144 DPI, so macOS sizes it in points and it stays sharp on Retina.

TITLE_RENDER_VERSION = 2  # bump when the drawing changes, to invalidate cached titles
TITLE_SCALE = 2  # pixels per point
TITLE_HEIGHT = 18  # image height (pt)
TITLE_CELLS = 10  # cells per title bar: each is 10%, two of the dropdown's 20
TITLE_CELL_PX, TITLE_CELL_GAP_PX = 5, 1  # cell width and the clear gap between cells (px)
TITLE_BAR_W = (TITLE_CELLS * TITLE_CELL_PX + (TITLE_CELLS - 1) * TITLE_CELL_GAP_PX) / float(TITLE_SCALE)  # pt
TITLE_BAR_H = 14.0  # pt
TITLE_PCT_CAP, TITLE_LABEL_CAP = 8.0, 7.0  # cap heights (pt) of bar text and labels
TITLE_LABEL_GAP, TITLE_BAR_GAP, TITLE_GROUP_GAP = 2.5, 4.0, 6.5  # pt
TITLE_INK_DARK, TITLE_INK_LIGHT = (29, 29, 31), (255, 255, 255)
TITLE_CACHE = "title.json"
_TITLE_LINE_RE = re.compile(r"^\| image=[A-Za-z0-9+/]+=*,[A-Za-z0-9+/]+=*$")

# Stroke font on a 7-unit cap height (y grows downward, baseline at 7). Each glyph
# is (advance, strokes); a stroke is a line ("L", x1, y1, x2, y2) or a circular
# arc ("A", cx, cy, r, from_deg, to_deg), angles clockwise from +x, or a dot ("D", x, y).
_GLYPHS = {
    "0": (4.0, [("A", 2, 2, 2, 180, 360), ("L", 4, 2, 4, 5), ("A", 2, 5, 2, 0, 180), ("L", 0, 5, 0, 2)]),
    "1": (2.3, [("L", 0, 1.3, 2.3, 0), ("L", 2.3, 0, 2.3, 7)]),
    "2": (4.0, [("A", 2, 2, 2, 180, 400), ("L", 3.53, 3.29, 0, 7), ("L", 0, 7, 4, 7)]),
    "3": (4.0, [("A", 2, 1.6, 1.6, 190, 450), ("A", 2, 5.1, 1.9, 270, 520)]),
    "4": (4.2, [("L", 3.2, 7, 3.2, 0), ("L", 3.2, 0, 0, 4.9), ("L", 0, 4.9, 4.2, 4.9)]),
    "5": (4.0, [("L", 3.8, 0, 0.6, 0), ("L", 0.6, 0, 0.75, 3.3), ("A", 2, 4.9, 2.05, 236, 520)]),
    "6": (4.0, [("A", 2, 5, 2, 0, 360), ("A", 5.5, 5, 5.4, 185, 245)]),
    "7": (4.0, [("L", 0, 0, 4, 0), ("L", 4, 0, 1.3, 7)]),
    "8": (4.0, [("A", 2, 1.65, 1.65, 0, 360), ("A", 2, 5.15, 1.85, 0, 360)]),
    "9": (4.0, [("A", 2, 2, 2, 0, 360), ("A", -1.5, 2, 5.4, 5, 65)]),
    "%": (4.8, [("A", 1.1, 1.2, 1.1, 0, 360), ("A", 3.7, 5.8, 1.1, 0, 360), ("L", 4.2, 0, 0.6, 7)]),
    "C": (4.1, [("A", 2.3, 2.3, 2.3, 180, 320), ("L", 0, 2.3, 0, 4.7), ("A", 2.3, 4.7, 2.3, 40, 180)]),
    "x": (3.6, [("L", 0, 2, 3.6, 7), ("L", 3.6, 2, 0, 7)]),
    "h": (3.6, [("L", 0, 0, 0, 7), ("A", 1.8, 3.8, 1.8, 180, 360), ("L", 3.6, 3.8, 3.6, 7)]),
    "w": (4.8, [("L", 0, 2, 1.2, 7), ("L", 1.2, 7, 2.4, 2.8), ("L", 2.4, 2.8, 3.6, 7), ("L", 3.6, 7, 4.8, 2)]),
    "k": (3.6, [("L", 0, 0, 0, 7), ("L", 3.4, 2, 0, 5.2), ("L", 1.3, 4, 3.6, 7)]),
    "d": (4.1, [("A", 2.05, 4.85, 2.05, 0, 360), ("L", 4.1, 0, 4.1, 7)]),
    "m": (5.2, [("L", 0, 2.2, 0, 7), ("A", 1.3, 3.5, 1.3, 180, 360), ("L", 2.6, 3.5, 2.6, 7),
                ("A", 3.9, 3.5, 1.3, 180, 360), ("L", 5.2, 3.5, 5.2, 7)]),
    "?": (3.6, [("A", 1.8, 1.8, 1.8, 180, 450), ("L", 1.8, 3.6, 1.8, 4.8), ("D", 1.8, 6.6)]),
    "-": (3.6, [("L", 0.2, 3.8, 3.4, 3.8)]),
    "…": (4.4, [("D", 0.3, 6.6), ("D", 2.2, 6.6), ("D", 4.1, 6.6)]),
    "*": (3.0, [("L", 1.5, 0, 1.5, 3.2), ("L", 0.1, 0.8, 2.9, 2.4), ("L", 2.9, 0.8, 0.1, 2.4)]),
    " ": (2.0, []),
}
_GLYPH_TRACKING = 1.5  # units between glyphs
_DOT_RADIUS = 0.4  # units beyond the stroke, so dots read at small sizes
_GLYPH_ALIASES = {"–": "-", "—": "-"}


def _hex_rgb(text):
    text = text.strip().lstrip("#")
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    """Blend color a toward b by t (0..1)."""
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def _luminance(rgb):
    def channel(value):
        value /= 255.0
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    """WCAG contrast ratio between two colors."""
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _ink_for(background):
    """Dark or light ink, whichever reads better on the background."""
    dark, light = TITLE_INK_DARK, TITLE_INK_LIGHT
    return dark if contrast(dark, background) >= contrast(light, background) else light


def title_palette(bar_color, appearance):
    """Opaque bar colors for one provider on a "light" or "dark" menu bar.

    The fill is the provider's existing light/dark color; the track is a pale
    (light) or deep (dark) tint of it. Text ink is picked per background so
    the percentage stays legible on both the filled and the empty part.
    """
    light, dark = bar_color.split(",")
    fill = _hex_rgb(light if appearance == "light" else dark)
    if appearance == "light":
        track = _mix(fill, (255, 255, 255), 0.8)
    else:
        track = _mix(fill, (0, 0, 0), 0.72)
    return {"fill": fill, "track": track, "border": fill, "label": fill,
            "ink_fill": _ink_for(fill), "ink_track": _ink_for(track)}


def _glyph(char):
    char = _GLYPH_ALIASES.get(char, char)
    return _GLYPHS.get(char) or _GLYPHS["?"]


def _text_units(text):
    glyphs = [_glyph(c) for c in text]
    return sum(g[0] for g in glyphs) + _GLYPH_TRACKING * max(0, len(glyphs) - 1)


def _seg_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length2))
    ex, ey = px - (x1 + t * dx), py - (y1 + t * dy)
    return (ex * ex + ey * ey) ** 0.5


def _arc_dist(px, py, cx, cy, r, a0, a1):
    dx, dy = px - cx, py - cy
    if a1 - a0 >= 360 or (math.degrees(math.atan2(dy, dx)) - a0) % 360 <= a1 - a0:
        return abs((dx * dx + dy * dy) ** 0.5 - r)
    best = None
    for angle in (a0, a1):
        ex = px - (cx + r * math.cos(math.radians(angle)))
        ey = py - (cy + r * math.sin(math.radians(angle)))
        dist = (ex * ex + ey * ey) ** 0.5
        best = dist if best is None else min(best, dist)
    return best


@functools.lru_cache(maxsize=64)
def text_mask(text, cap_px):
    """Anti-aliased coverage of text drawn with the stroke font.

    Returns (width, height, rows) where rows[y][x] is coverage in 0..1 and the
    cap height spans rows pad..pad+cap_px.
    """
    unit = cap_px / 7.0
    half = max(1.0, cap_px * 0.068)  # half the stroke width, in pixels
    pad = int(half + 2)
    width = int(_text_units(text) * unit + 2 * pad + 0.999)
    height = int(cap_px + 2 * pad + 0.999)
    rows = [[0.0] * width for _ in range(height)]
    origin = pad
    for char in text:
        advance, strokes = _glyph(char)
        if strokes:
            x_lo = max(0, int(origin - half - 1))
            x_hi = min(width, int(origin + advance * unit + half + 2))
            for y in range(height):
                uy = (y + 0.5 - pad) / unit
                row = rows[y]
                for x in range(x_lo, x_hi):
                    ux = (x + 0.5 - origin) / unit
                    dist = None
                    for stroke in strokes:
                        if stroke[0] == "L":
                            d = _seg_dist(ux, uy, *stroke[1:])
                        elif stroke[0] == "D":
                            d = max(0.0, _seg_dist(ux, uy, *stroke[1:3], *stroke[1:3]) - _DOT_RADIUS)
                        else:
                            d = _arc_dist(ux, uy, *stroke[1:])
                        dist = d if dist is None else min(dist, d)
                    cover = half + 0.5 - dist * unit
                    if cover > 0:
                        row[x] = max(row[x], min(1.0, cover))
        origin += (advance + _GLYPH_TRACKING) * unit
    return width, height, rows


class _Canvas:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.px = bytearray(width * height * 4)

    def put(self, x, y, rgb, alpha):
        if alpha <= 0 or not (0 <= x < self.width and 0 <= y < self.height):
            return
        i = (y * self.width + x) * 4
        if alpha >= 1 or not self.px[i + 3]:
            self.px[i:i + 4] = bytes((int(round(rgb[0])), int(round(rgb[1])), int(round(rgb[2])),
                                      int(round(min(1.0, alpha) * 255))))
            return
        old_a = self.px[i + 3] / 255.0
        out_a = alpha + old_a * (1 - alpha)
        for c in range(3):
            blended = (rgb[c] * alpha + self.px[i + c] * old_a * (1 - alpha)) / out_a
            self.px[i + c] = int(round(blended))
        self.px[i + 3] = int(round(out_a * 255))

    def draw_mask(self, mask, left, top, rgb):
        _w, _h, rows = mask
        for y, row in enumerate(rows):
            for x, cover in enumerate(row):
                if cover > 0:
                    self.put(left + x, top + y, rgb, cover)

    def png(self, scale=TITLE_SCALE):
        def chunk(kind, data):
            body = kind + data
            return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

        stride = self.width * 4
        raw = b"".join(b"\x00" + bytes(self.px[y * stride:(y + 1) * stride]) for y in range(self.height))
        ppm = int(round(72 * scale / 0.0254))  # pixels per meter: 144 DPI at 2x
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0))
                + chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1))
                + chunk(b"IDAT", zlib.compress(raw, 9))
                + chunk(b"IEND", b""))


def title_spec(state, now):
    """What the menu-bar title shows: Claude's 5-hour and weekly windows and
    Codex's tightest current window (from the main `codex` bucket when it has
    one), each as {"label", "used", "text"}.

    `used` is None for a placeholder bar: "…" before the first reading, "–" when
    the reading has no current window. An unavailable provider (an error with no
    reading) is left out; the result is empty when every provider is.
    """
    groups = []
    for name, _title, abbr, _page, color in PROVIDERS:
        st = state[name]
        if is_unavailable(st):
            continue
        data = st.get("data")
        windows = current_windows(data, now)
        placeholder = "–" if data else "…"
        if name == "claude":
            by_key = {w.get("key"): w for w in windows}
            picks = [("5h", by_key.get("five_hour")), ("wk", by_key.get("seven_day"))]
        else:
            main = [w for w in windows if str(w.get("key") or "").startswith("codex:")]
            top = max(main or windows, key=lambda w: w["used"]) if windows else None
            label = ""
            if top:  # the window length alone: bucket names do not fit the title font
                label = window_names(top["minutes"])[0] if top.get("minutes") else \
                    (str(top.get("short") or "").split() or ["?"])[-1]
            picks = [(label, top)]
        bars = [{"label": label, "used": w["used"] if w else None,
                 "text": fmt_pct(w["used"]) if w else placeholder} for label, w in picks]
        groups.append({"provider": name, "abbr": abbr, "color": color, "bars": bars,
                       "stale": is_stale(st, now) and bool(windows)})
    return groups


def title_layout(groups):
    """Place every label, bar and stale marker, in pixels. Returns (width, items)."""
    s = TITLE_SCALE
    items, x = [], 0.0
    for gi, group in enumerate(groups):
        if gi:
            x += TITLE_GROUP_GAP * s
        for bi, bar in enumerate(group["bars"]):
            if bi:
                x += TITLE_BAR_GAP * s
            label = (group["abbr"] + " " if bi == 0 else "") + bar["label"]
            label = label.strip()
            if label:
                items.append({"kind": "label", "x": x, "text": label, "group": group})
                x += _text_units(label) * TITLE_LABEL_CAP * s / 7.0 + TITLE_LABEL_GAP * s
            x = float(round(x))  # cells sit on whole pixels, so their edges stay square
            items.append({"kind": "bar", "x": x, "bar": bar, "group": group})
            x += TITLE_BAR_W * s
        if group["stale"]:
            x += 1.0 * s
            items.append({"kind": "label", "x": x, "text": "*", "group": group})
            x += _text_units("*") * TITLE_LABEL_CAP * s / 7.0
    return int(x + 2), items


def bar_cells(left, used):
    """Pixel columns of a title bar's cells starting at `left`: [(x0, x1, filled)]."""
    left = int(round(left))
    filled = filled_cells(used, TITLE_CELLS)
    pitch = TITLE_CELL_PX + TITLE_CELL_GAP_PX
    return [(left + i * pitch, left + i * pitch + TITLE_CELL_PX, i < filled) for i in range(TITLE_CELLS)]


def _draw_bar(canvas, left, top, bar, palette):
    """One block bar: square cells, filled for the share used, with the
    percentage on top, inked per pixel for the fill or the track under it."""
    s = TITLE_SCALE
    top = int(round(top))
    bottom = top + int(round(TITLE_BAR_H * s))
    cells = bar_cells(left, bar["used"])
    x0, x1 = cells[0][0], cells[-1][1]
    mw, mh, mrows = text_mask(bar["text"], TITLE_PCT_CAP * s)
    tx = int(round(x0 + (x1 - x0 - mw) / 2.0))
    ty = int(round(top + (bottom - top - mh) / 2.0))
    # Each column is a cell (opaque body) or a gap (clear, but text still drawn).
    columns = {}
    for cx0, cx1, filled in cells:
        for x in range(cx0, cx1):
            columns[x] = (True, filled)
    for x in range(x0, x1):
        if x not in columns:
            columns[x] = (False, columns[x - 1][1])
    for y in range(top, bottom):
        my = y - ty
        mrow = mrows[my] if 0 <= my < mh else None
        for x in range(x0, x1):
            in_cell, filled = columns[x]
            mx = x - tx
            cover = mrow[mx] if mrow is not None and 0 <= mx < mw else 0.0
            ink = palette["ink_fill"] if filled else palette["ink_track"]
            if in_cell:
                body = palette["fill"] if filled else palette["track"]
                canvas.put(x, y, _mix(body, ink, cover) if cover > 0 else body, 1.0)
            elif cover > 0:
                canvas.put(x, y, ink, cover)


def title_png(groups, appearance):
    """PNG bytes of the title for a "light" or "dark" menu bar."""
    s = TITLE_SCALE
    width, items = title_layout(groups)
    height = TITLE_HEIGHT * s
    canvas = _Canvas(width, height)
    bar_top = (height - TITLE_BAR_H * s) / 2.0
    for item in items:
        palette = title_palette(item["group"]["color"], appearance)
        if item["kind"] == "bar":
            _draw_bar(canvas, item["x"], bar_top, item["bar"], palette)
        else:
            mask = text_mask(item["text"], TITLE_LABEL_CAP * s)
            pad = (mask[1] - TITLE_LABEL_CAP * s) / 2.0
            top = int(round((height - TITLE_LABEL_CAP * s) / 2.0 - pad))
            canvas.draw_mask(mask, int(round(item["x"] - pad)), top, palette["label"])
    return canvas.png()


def title_image_line(groups):
    """SwiftBar title line with light and dark variants of the bar image."""
    light = base64.b64encode(title_png(groups, "light")).decode("ascii")
    dark = base64.b64encode(title_png(groups, "dark")).decode("ascii")
    return "| image=%s,%s" % (light, dark)


def _title_cache_key(groups):
    blob = json.dumps([TITLE_RENDER_VERSION, groups], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_cached_title(cdir, key):
    try:
        with open(os.path.join(cdir, TITLE_CACHE), "r", encoding="ascii") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("key") != key:
        return None
    line = cached.get("line")
    return line if isinstance(line, str) and _TITLE_LINE_RE.match(line) else None


def save_cached_title(cdir, key, line):
    """Keep only the latest title (non-secret usage numbers) in an owner-only file."""
    ensure_private_dir(cdir)
    fd, tmp = tempfile.mkstemp(prefix=".title-", suffix=".json", dir=cdir)  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            json.dump({"key": key, "line": line}, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, os.path.join(cdir, TITLE_CACHE))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def text_title(state, now):
    parts = [title_part(abbr, state[name], now) for name, _t, abbr, _p, _c in PROVIDERS
             if not is_unavailable(state[name])]
    return " · ".join(parts) or UNAVAILABLE_TITLE


def menu_title(state, now, cdir=None):
    """The bar-image title, reused from the cache when nothing changed. Falls
    back to the compact text title if the image cannot be drawn, and uses the
    text error title when every provider is unavailable."""
    try:
        groups = title_spec(state, now)
        if not groups:
            return UNAVAILABLE_TITLE
        key = _title_cache_key(groups)
        line = load_cached_title(cdir, key) if cdir else None
        if line is None:
            line = title_image_line(groups)
            if cdir:
                try:
                    save_cached_title(cdir, key, line)
                except OSError:
                    pass
        return line
    except Exception:  # never let drawing break the menu
        return text_title(state, now)


def provider_lines(title, st, now, bar_color=DIM_COLOR):
    data = st.get("data") or {}
    plan = data.get("plan") or st.get("plan")
    lines = ["%s%s" % (title, " · " + clean(plan).title() if plan else "")]
    windows = data.get("windows") or []
    width = max([len(clean(w["name"])) for w in windows] + [10])
    for window in windows:
        lines += _window_rows(window, width, now, bar_color)
    dim = " | size=11 color=" + DIM_COLOR
    if data:
        if not windows:
            lines.append("No usage windows reported" + dim)
        note = "Updated " + fmt_age(now - (data.get("observed_at") or now))
        if data.get("source") == "session":
            note += " · from local Codex session log"
        if is_stale(st, now):
            note += " · stale"
        lines.append(note + dim)
    error = st.get("error")
    if error:
        message = "⚠ " + clean(error.get("message") or "Unknown error")
        if (st.get("backoff_until") or 0) > now:
            message += " · next try in " + fmt_duration(st["backoff_until"] - now)
        lines.append(message + " | size=11")
    elif not data:
        lines.append("Waiting for the first reading…" + dim)
    return lines


def ansi256(hex_color):
    """Nearest xterm-256 palette index; SwiftBar's ANSI parser supports only `38;5;N`."""
    r, g, b = (int(hex_color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    levels = [0, 95, 135, 175, 215, 255]
    cube = [min(range(6), key=lambda i: abs(levels[i] - v)) for v in (r, g, b)]
    candidates = [(16 + 36 * cube[0] + 6 * cube[1] + cube[2], tuple(levels[i] for i in cube))]
    candidates += [(232 + i, (8 + 10 * i,) * 3) for i in range(24)]
    return min(candidates, key=lambda c: sum((x - y) ** 2 for x, y in zip(c[1], (r, g, b))))[0]


# Dropdown bar shades (xterm-256 index for light, dark menus), picked darker
# than the nearest match to the provider colors for legibility.
ANSI_SHADES = {CLAUDE_BAR_COLOR: (136, 172), CODEX_BAR_COLOR: (55, 98)}


def static_line(line, dark=None):
    """Make an informational dropdown row non-clickable.

    SwiftBar 2.1.1 gives any `color=` row a menu action so it renders enabled
    (and ignores `disabled=`), so the color is moved into ANSI escapes, which
    leave the row action-free. `dark` picks the variant of a light,dark pair
    (default: SwiftBar's OS_APPEARANCE)."""
    if dark is None:
        dark = os.environ.get("OS_APPEARANCE", "").lower() == "dark"
    text, _sep, params = line.partition(" | ")
    rest, color = [], None
    for param in params.split():
        if param.startswith("color="):
            value = param[len("color="):]
            if value in ANSI_SHADES:
                color = ANSI_SHADES[value][1 if dark else 0]
            else:
                variants = value.split(",")
                color = ansi256(variants[-1] if dark else variants[0])
        else:
            rest.append(param)
    if color is not None:
        text = "\x1b[38;5;%dm%s\x1b[0m" % (color, text)
        rest.append("ansi=true")
    return text + " | " + " ".join(["disabled=true"] + rest)


def render(state, now, refreshing=False, title=None):
    """The full SwiftBar output. `title` defaults to the compact text title.
    Every row above the explicit actions is informational and disabled."""
    info = []
    for name, provider_title, _abbr, _page, bar_color in PROVIDERS:
        info += [static_line(l) for l in provider_lines(provider_title, state[name], now, bar_color)]
        info.append("---")
    if refreshing:
        info.append(static_line("Refreshing… | size=11 color=" + DIM_COLOR))
    lines = [title or text_title(state, now), "---"] + info + [
        "Open Claude usage page | href=" + CLAUDE_USAGE_PAGE,
        "Open Codex usage page | href=" + CODEX_USAGE_PAGE,
        "Refresh now | refresh=true",
    ]
    return "\n".join(lines) + "\n"


def foreground(cdir, now, reason=None, spawn=spawn_worker):
    """Render from cache; start a background fetch if anything is due. Never blocks on I/O."""
    state = load_state(cdir)
    force = reason == "MenuAction"
    refreshing = fetch_in_progress(cdir)
    due = due_providers(state, now, force)
    if due and not refreshing:
        spawn(due, force)
        refreshing = True
    return render(state, now, refreshing, menu_title(state, now, cdir))


def main(argv):
    os.umask(0o077)
    args = argv[1:]
    if "--fetch" in args:
        providers = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--provider"]
        if run_worker(providers or ["codex", "claude"], force="--force" in args):
            cdir = cache_dir()
            menu_title(load_state(cdir), time.time(), cdir)  # pre-draw so the re-render is a cache hit
            notify_swiftbar()
        return 0
    sys.stdout.write(foreground(cache_dir(), time.time(), os.environ.get("SWIFTBAR_PLUGIN_REFRESH_REASON")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
