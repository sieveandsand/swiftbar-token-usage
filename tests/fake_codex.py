#!/usr/bin/env python3
"""Stand-in for `codex app-server` in tests: speaks the stdio JSON-RPC subset the
plugin uses and records what it was sent. No network, no real Codex."""
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_CODEX_MODE", "ok")
LOG = os.environ.get("FAKE_CODEX_LOG")
FIXTURE = os.environ.get("FAKE_CODEX_FIXTURE")


def log(entry):
    if LOG:
        with open(LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")


def reply(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


log({"pid": os.getpid(), "argv": sys.argv[1:]})
if MODE == "hang":
    time.sleep(60)
for line in sys.stdin:
    message = json.loads(line)
    log({"method": message.get("method"), "params": message.get("params")})
    if message.get("method") == "initialize":
        reply({"method": "configWarning", "params": {"summary": "noise before the response"}})
        reply({"id": message["id"], "result": {"userAgent": "fake-codex/0"}})
    elif message.get("method") == "account/rateLimits/read":
        if MODE == "error":
            reply({"id": message["id"], "error": {"code": -32600, "message": "not signed in"}})
        else:
            with open(FIXTURE) as fh:
                reply({"id": message["id"], "result": json.load(fh)})
            if MODE == "linger":
                time.sleep(60)
