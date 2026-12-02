"""The Antigravity source: the collector that runs agy, the feeder's reader of its
file, the collector's unit and timer, setup, and the status step (SR-197).

Every assertion is made against the OTHER side of a contract where there is one:

  * agy's real answers, captured 2026-11-22 (tests/fixtures/antigravity/):
      usage-ok-2026-11-22.json         a signed-in `agy -p /usage --output-format json`
                                       (agy 1.5.14, the Owner's Pro plan; no account data)
      usage-ok-2026-11-28.json         the same command six days later (agy 1.5.18, dev PC):
                                       Argon folded into the Gemini pool, and the unused
                                       Claude+GPT pool's reset is the 1970 epoch
      usage-noauth-2026-11-22.stdout.json / .stderr.txt
                                       the same command with no login: exit 1 after
                                       agy's own 60 s wait. In the stderr copy the
                                       OAuth URL's client_id, code_challenge, scope and
                                       state are elided; the tests put a canary back in.
  * the file the feeder reads is WRITTEN BY THE COLLECTOR'S OWN CODE
    (`result_record` + `write_result`), never hand-built JSON;
  * the wire body NagLight receives, through the real `run_cycle` and reader;
  * the shipped unit and timer files, and the real setup-ai-usage.sh.

Verifies: TC-2240..TC-2243, TC-2245, TC-2247 (SR-197; LLR-1730..LLR-1733, LLR-1735)
"""

import calendar
import configparser
import http.server
import importlib.util
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ai_usage_sources_and_auth as ts   # noqa: E402  (run_setup: the real setup script, stubbed)
import test_ai_cli_integration as ti          # noqa: E402  (Box: the real status step, stubbed)

REPO = Path(__file__).resolve().parents[1]
AI_DIR = REPO / "stack" / "ai-usage"
FIX = REPO / "tests" / "fixtures" / "antigravity"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


feeder = _load("ai_usage_feeder_antigravity", AI_DIR / "ai_usage_feeder.py")
collector = _load("antigravity_usage_collect_under_test", AI_DIR / "antigravity_usage_collect.py")
REAL_PROBE = collector.probe_google_oauth


@pytest.fixture(autouse=True)
def probe_calls(monkeypatch):
    """No test reaches Google. The collector's probe answers "answered" (what Google's
    endpoint says to a bare GET) unless a test passes its own, and every call is counted.
    The real probe is tested against local servers below (REAL_PROBE)."""
    calls = []

    def answered():
        calls.append("probe")
        return "answered"

    monkeypatch.setattr(collector, "probe_google_oauth", answered)
    return calls

OK_TEXT = (FIX / "usage-ok-2026-11-22.json").read_text(encoding="utf-8")
OK_DOC = json.loads(OK_TEXT)
USAGE = OK_DOC["command"]["data"]
NOAUTH_OUT = (FIX / "usage-noauth-2026-11-22.stdout.json").read_bytes()
NOAUTH_ERR_TEXT = (FIX / "usage-noauth-2026-11-22.stderr.txt").read_text(encoding="utf-8")
# A live sign-in link carries a `state`; this one stands for it and must never surface.
CANARY = "CANARYSTATE7f3a91c0e5d24b8a"
NOAUTH_ERR = NOAUTH_ERR_TEXT.replace("state=<elided>", "state=" + CANARY).encode("utf-8")
assert CANARY.encode() in NOAUTH_ERR


def _utc(text):
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


# The fixture was read at 18:03:10 UTC: the two never-used pools report a reset
# exactly one window from the moment of asking (plan 2.4).
OBSERVED = _utc("2026-11-22T18:03:10Z")
NOW = OBSERVED + 60
IDS = {"gemini-5h": "ai-usage-antigravity-session", "gemini-weekly": "ai-usage-antigravity-weekly",
       "3p-5h": "ai-usage-antigravity3p-session", "3p-weekly": "ai-usage-antigravity3p-weekly"}
# Argon's pool ended 2026-11-23 (folded into the Gemini pool). The 11-22 answer still
# carries its group, which is now an id the reader does not name, so it is ignored.
ARGON_BUCKET, ARGON_GAUGE = "gemini-argon-wtu-weekly", "ai-usage-antigravityargon-weekly"
CREDENTIAL = ".gemini/antigravity-cli/antigravity-oauth-token"


def fractions(usage=USAGE):
    return {b["id"]: b["remaining_fraction"] for g in usage["groups"] for b in g["buckets"]}


def usage_with(edit):
    """A deep copy of the observed usage with `edit(bucket_by_id, groups)` applied."""
    usage = json.loads(json.dumps(USAGE))
    by_id = {b["id"]: b for g in usage["groups"] for b in g["buckets"]}
    edit(by_id, usage["groups"])
    return usage


def drop(bucket_id):
    def edit(by_id, groups):
        for group in groups:
            group["buckets"] = [b for b in group["buckets"] if b["id"] != bucket_id]
    return edit


# ═══════════════════════════════════════════════════════════════════════════
# TC-2240 - the collector: one agy run, classified, never copied (LLR-1730)
# ═══════════════════════════════════════════════════════════════════════════

def test_the_command_is_usage_json_and_the_child_gets_both_controls_tc2240():
    assert collector.agy_argv() == ["/usr/local/bin/agy", "-p", "/usage", "--output-format", "json",
                                    "--print-timeout", "60s"]
    env = collector.child_env({"HOME": "/home/x", "PATH": "/opt/evil:/usr/bin",
                               "AGY_CLI_DISABLE_AUTO_UPDATE": "false"})
    assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true" and env["AGY_CLI_HIDE_ACCOUNT_INFO"] == "true"
    assert env["HOME"] == "/home/x"


def test_the_observed_answer_is_ok_and_keeps_command_data_only_tc2240():
    outcome, detail, usage = collector.classify(0, OK_TEXT.encode("utf-8"), b"", None)
    assert (outcome, detail) == ("ok", "ok")
    assert usage == USAGE and "response" not in usage and "conversation_id" not in usage


def test_the_observed_dead_login_is_auth_from_agys_own_answer_tc2240():
    assert collector.classify(1, NOAUTH_OUT, NOAUTH_ERR, None) == ("auth", "auth-answer", None)
    # The stderr sign-in line alone is enough (agy printed no JSON, or something else).
    assert collector.classify(1, b"", NOAUTH_ERR, None) == ("auth", "auth-prompt", None)
    assert collector.classify(None, b"", NOAUTH_ERR, "timeout") == ("auth", "auth-prompt", None)


@pytest.mark.parametrize("case,expect", [
    ((None, b"", b"", "launch"), "launch"),
    ((None, b"", b"", "timeout"), "timeout"),
    ((0, b"", b"", None), "no-json"),
    ((0, b"Loading...\nnot json\n", b"", None), "no-json"),
    ((1, OK_TEXT.encode(), b"", None), "exit"),
    ((0, json.dumps(dict(OK_DOC, status="PARTIAL")).encode(), b"", None), "status"),
    ((0, json.dumps(dict(OK_DOC, command={"name": "usage", "data": {"groups": {}}})).encode(), b"", None), "shape"),
    ((0, json.dumps(dict(OK_DOC, command=None)).encode(), b"", None), "shape"),
    ((0, b"{" + b" " * (collector.MAX_ANSWER_BYTES + 1) + b"}", b"", None), "too-large"),
    # An ERROR that is not about authentication is an error, not a dead login.
    ((1, json.dumps({"status": "ERROR", "error": "network unreachable"}).encode(), b"", None), "exit"),
])
def test_everything_else_is_an_error_with_a_fixed_detail_tc2240(case, expect):
    outcome, detail, usage = collector.classify(*case)
    assert (outcome, detail, usage) == ("error", expect, None)
    assert detail in collector.DETAILS


NETWORK_ERROR_OUT = (b'{"conversation_id":"","status":"ERROR","response":"","error":"failed to fetch usage: '
                     b'Post \\"https://cloudcode-pa.googleapis.com/v1internal:fetchUserQuota\\": dial tcp: lookup '
                     b'cloudcode-pa.googleapis.com: no such host","duration_seconds":0,"num_turns":0,'
                     b'"finished_reason":"error"}\n')
NETWORK_ERROR_ERR = b"Error: failed to fetch usage: dial tcp: lookup cloudcode-pa.googleapis.com: no such host\n"
TOKEN_FETCH_OUT = (b'{"status":"ERROR","error":"oauth2: cannot fetch token: Post \\"https://oauth2.googleapis.com/'
                   b'token\\": context deadline exceeded","finished_reason":"error"}\n')
AMBIGUOUS_OUT = b'{"status":"ERROR","error":"authentication server unavailable, try again"}\n'


@pytest.mark.parametrize("raw,expect", [
    # agy's REAL no-login answer, exactly as captured (exit 1, the JSON line, the prompt on stderr)
    ((1, NOAUTH_OUT, NOAUTH_ERR, None), ("auth", "auth-answer")),
    # the same stderr with no JSON at all
    ((1, b"", NOAUTH_ERR, None), ("auth", "auth-prompt")),
    # a non-auth agy ERROR (a network failure, synthetic: not measured) is an error, not a dead login
    ((1, NETWORK_ERROR_OUT, NETWORK_ERROR_ERR, None), ("error", "exit")),
    # a refresh that could not reach Google's token endpoint, worded without "authentication"
    ((1, TOKEN_FETCH_OUT, b"", None), ("error", "exit")),
    # a timeout with no sign-in prompt on stderr is an error, whatever partial output it left
    ((None, b'{"status":', b"Loading...\n", "timeout"), ("error", "timeout")),
    ((None, b"", b"", "timeout"), ("error", "timeout")),
], ids=["no-login-fixture", "prompt-only", "network-error", "token-endpoint", "timeout-partial", "timeout-silent"])
def test_raw_agy_outputs_classify_as_measured_tc2240(raw, expect):
    assert collector.classify(*raw)[:2] == expect


def test_an_ambiguous_auth_worded_error_is_auth_and_the_feeders_streak_is_what_bounds_it_tc2240():
    """The UNMEASURED case (fix round 1): agy's words during an OAuth outage might mention
    authentication. The collector cannot tell, so it says "auth"; one such run never greys a
    ring (see the streak tests below)."""
    assert collector.classify(1, AMBIGUOUS_OUT, b"", None)[:2] == ("auth", "auth-answer")
    assert feeder.OBSERVED_AUTH_CONFIRM_OBSERVATIONS == 3 and feeder.OBSERVED_AUTH_CONFIRM_SECONDS == 900


# ---- fix round 2: an auth answer is checked against Google's sign-in endpoint ----

@pytest.mark.parametrize("word,expect", [
    ("unreachable", ("error", "auth-endpoint-unreachable")),
    ("failing", ("error", "auth-endpoint-failing")),
    ("answered", ("auth", "auth-answer")),
])
def test_an_auth_answer_is_checked_against_google_before_it_is_written_tc2240(tmp_path, word, expect):
    calls = []

    def probe():
        calls.append(word)
        return word

    state = tmp_path / "collector"
    state.mkdir()
    outcome, detail, path = collector.collect(
        agy="/no/agy", state_dir=str(state), clock=lambda: OBSERVED, environ={"HOME": str(tmp_path)},
        runner=lambda a, t, e: (1, NOAUTH_OUT, NOAUTH_ERR, None), probe=probe)
    assert (outcome, detail) == expect and calls == [word]
    text = Path(path).read_text(encoding="utf-8")
    record = json.loads(text)
    assert (record["outcome"], record["detail"]) == (expect[0], collector.DETAILS[expect[1]])
    assert record["observed_at"] == OBSERVED, "the stamp is when agy answered, not the probe"
    assert CANARY not in text and "oauth2.googleapis.com" not in text


@pytest.mark.parametrize("raw", [(0, OK_TEXT.encode(), b"", None), (1, NETWORK_ERROR_OUT, NETWORK_ERROR_ERR, None),
                                 (None, b"", b"", "timeout"), (None, b"", b"", "launch")],
                         ids=["ok", "network-error", "timeout", "launch"])
def test_the_probe_is_never_attempted_for_a_run_that_is_not_auth_tc2240(tmp_path, raw):
    calls = []
    state = tmp_path / "collector"
    state.mkdir()
    collector.collect(agy="/no/agy", state_dir=str(state), clock=lambda: OBSERVED, environ={},
                      runner=lambda a, t, e: raw, probe=lambda: calls.append(1) or "unreachable")
    assert calls == []


def test_the_default_probe_is_the_real_one_looked_up_at_call_time(tmp_path, probe_calls):
    state = tmp_path / "collector"
    state.mkdir()
    collector.collect(agy="/no/agy", state_dir=str(state), clock=lambda: OBSERVED, environ={},
                      runner=lambda a, t, e: (1, NOAUTH_OUT, NOAUTH_ERR, None))
    assert probe_calls == ["probe"]
    assert REAL_PROBE.__defaults__[0] == "https://oauth2.googleapis.com/token"


class _Endpoint(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status = self.server.status
        if status == "hang":
            time.sleep(4)
            return
        self.send_response(status)
        if 300 <= status < 400:
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")     # never followed
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def local_endpoint():
    servers = []

    def start(status):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Endpoint)
        server.status = status
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return "http://127.0.0.1:%d/token" % server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status,word", [(400, "answered"), (405, "answered"), (200, "answered"),
                                         (302, "answered"), (500, "failing"), (503, "failing")])
def test_the_real_probe_reads_any_http_answer_and_calls_5xx_failing_tc2240(local_endpoint, status, word):
    assert REAL_PROBE(url=local_endpoint(status), timeout=5, bound=10) == word


def test_the_real_probe_calls_no_answer_unreachable_within_its_bound_tc2240(local_endpoint):
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    assert REAL_PROBE(url="http://127.0.0.1:%d/token" % port, timeout=2, bound=5) == "unreachable"
    started = time.monotonic()
    assert REAL_PROBE(url=local_endpoint("hang"), timeout=0.5, bound=2) == "unreachable"
    assert time.monotonic() - started < 3.5
    assert REAL_PROBE(url="https://no-such-host.invalid/token", timeout=2, bound=4) == "unreachable"


def test_a_noisy_prefix_line_does_not_hide_the_answer_tc2240():
    out = b"Checking for updates... skipped\n" + OK_TEXT.encode("utf-8")
    assert collector.classify(0, out, b"", None)[0] == "ok"


def _collect(tmp_path, runner, clock=lambda: OBSERVED):
    state = tmp_path / "collector"
    state.mkdir(exist_ok=True)
    outcome, detail, path = collector.collect(agy="/no/agy", state_dir=str(state), runner=runner,
                                              clock=clock, environ={"HOME": str(tmp_path)})
    return outcome, detail, Path(path)


def test_the_file_is_the_documented_record_written_0600_and_atomically_tc2240(tmp_path):
    seen = {}

    def runner(argv, timeout, env):
        seen.update(argv=argv, timeout=timeout, env=env)
        return 0, OK_TEXT.encode("utf-8"), b"", None

    outcome, detail, path = _collect(tmp_path, runner)
    assert seen["argv"][1:] == ["-p", "/usage", "--output-format", "json", "--print-timeout", "60s"]
    assert seen["timeout"] == collector.HARD_TIMEOUT_SECONDS
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {"schema": 1, "observed_at": OBSERVED, "outcome": "ok",
                      "detail": collector.DETAILS["ok"], "usage": USAGE}
    assert sorted(p.name for p in path.parent.iterdir()) == ["usage.json"], "temp file left behind"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_dead_login_writes_auth_and_nothing_agy_printed_reaches_the_file_or_the_journal_tc2240(
        tmp_path, monkeypatch, capsys):
    def runner(argv, timeout, env):
        return 1, NOAUTH_OUT, NOAUTH_ERR, None

    outcome, detail, path = _collect(tmp_path, runner)
    text = path.read_text(encoding="utf-8")
    record = json.loads(text)
    assert (record["outcome"], record["usage"]) == ("auth", None)
    assert record["detail"] in collector.DETAILS.values()
    for leaked in (CANARY, "accounts.google.com", "oauth2", "client_id", "Waiting for"):
        assert leaked not in text
    # main() prints one fixed line and exits 4 (the Gemini keeper's DEAD LOGIN code).
    monkeypatch.setattr(collector, "run_agy", lambda argv, timeout, env: (1, NOAUTH_OUT, NOAUTH_ERR, None))
    monkeypatch.setenv("STATE_DIRECTORY", str(path.parent))
    assert collector.main() == 4
    printed = capsys.readouterr()
    assert printed.out.strip() == "antigravity-usage: outcome=auth detail=" + collector.DETAILS["auth-answer"]
    assert CANARY not in printed.out + printed.err and printed.err == ""


def test_stderr_is_never_kept_even_on_success_tc2240(tmp_path):
    outcome, _detail, path = _collect(tmp_path, lambda a, t, e: (0, OK_TEXT.encode(), b"debug " + CANARY.encode(), None))
    assert outcome == "ok" and CANARY not in path.read_text(encoding="utf-8")


def test_an_unwritable_state_dir_is_exit_2_and_says_so_without_agys_words(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(collector, "run_agy", lambda argv, timeout, env: (1, NOAUTH_OUT, NOAUTH_ERR, None))
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "no" / "such" / "dir"))
    assert collector.main() == 2
    out = capsys.readouterr().out
    assert "FAILED to write" in out and CANARY not in out


def test_the_collector_never_opens_the_login_file_tc2240(tmp_path, monkeypatch):
    """It has no business with the token: agy reads its own login."""
    home = tmp_path / "home"
    token = home / CREDENTIAL
    token.parent.mkdir(parents=True)
    token.write_text("token-" + CANARY, encoding="utf-8")
    opened = []
    real_open, real_os_open = open, os.open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    monkeypatch.setattr(collector.os, "open", lambda p, *a, **k: (opened.append(str(p)), real_os_open(p, *a, **k))[1])
    state = tmp_path / "collector"
    state.mkdir()
    collector.collect(agy="/no/agy", state_dir=str(state), clock=lambda: OBSERVED,
                      runner=lambda a, t, e: (0, OK_TEXT.encode(), b"", None), environ={"HOME": str(home)})
    assert opened and not [p for p in opened if "antigravity-oauth-token" in p or "antigravity-cli" in p]


FAKE_AGY = r'''
import json, os, sys, time
log = os.environ.get("FAKE_AGY_LOG")
if log:
    with open(log, "w", encoding="utf-8") as h:
        json.dump({"argv": sys.argv[1:], "stdin": sys.stdin.read(),
                   "update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                   "hide": os.environ.get("AGY_CLI_HIDE_ACCOUNT_INFO")}, h)
mode = os.environ.get("FAKE_AGY_MODE", "ok")
if mode == "hang":
    time.sleep(60)
if mode == "ok":
    sys.stdout.write(open(os.environ["FAKE_AGY_OK"], encoding="utf-8").read())
    sys.exit(0)
sys.stdout.write(open(os.environ["FAKE_AGY_NOAUTH_OUT"], encoding="utf-8").read())
sys.stderr.write(open(os.environ["FAKE_AGY_NOAUTH_ERR"], encoding="utf-8").read())
sys.exit(1)
'''


@pytest.fixture
def fake_agy(tmp_path):
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE_AGY, encoding="utf-8")
    err = tmp_path / "noauth.err"
    err.write_bytes(NOAUTH_ERR)
    env = dict(os.environ, FAKE_AGY_OK=str(FIX / "usage-ok-2026-11-22.json"),
               FAKE_AGY_NOAUTH_OUT=str(FIX / "usage-noauth-2026-11-22.stdout.json"),
               FAKE_AGY_NOAUTH_ERR=str(err), FAKE_AGY_LOG=str(tmp_path / "agy.log"))

    def runner(argv, timeout, child):
        # The real run_agy, on a real process, with the collector's own argv tail and env.
        return collector.run_agy([sys.executable, str(script)] + argv[1:], timeout, child)

    return env, runner, tmp_path / "agy.log"


@pytest.mark.parametrize("mode,outcome", [("ok", "ok"), ("noauth", "auth")])
def test_a_real_process_end_to_end_tc2240(tmp_path, fake_agy, mode, outcome):
    env, runner, log = fake_agy
    env["FAKE_AGY_MODE"] = mode
    state = tmp_path / "collector"
    state.mkdir()
    got, _detail, path = collector.collect(agy="/x/agy", state_dir=str(state), runner=runner,
                                           clock=lambda: OBSERVED, environ=env)
    assert got == outcome
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert seen["argv"] == ["-p", "/usage", "--output-format", "json", "--print-timeout", "60s"]
    assert seen["stdin"] == "", "stdin must be /dev/null, never a terminal agy could wait on"
    assert seen["update"] == "true" and seen["hide"] == "true"
    assert CANARY not in Path(path).read_text(encoding="utf-8")


def test_a_hung_agy_is_killed_at_the_hard_bound_tc2240(tmp_path, fake_agy):
    env, _runner, _log = fake_agy
    env["FAKE_AGY_MODE"] = "hang"
    started = time.monotonic()
    rc, out, err, why = collector.run_agy([sys.executable, str(tmp_path / "fake_agy.py")], 2, env)
    assert why == "timeout" and rc is None
    assert time.monotonic() - started < 30
    assert collector.classify(rc, out, err, why)[:2] == ("error", "timeout")


def test_the_whole_run_sits_above_agys_own_wait_and_inside_the_units_timeout_tc2240():
    unit = (AI_DIR / "homehub-antigravity-usage.service").read_text(encoding="utf-8")
    timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", unit, re.M).group(1))
    assert 60 < collector.HARD_TIMEOUT_SECONDS
    assert collector.PROBE_TIMEOUT_SECONDS < collector.PROBE_BOUND_SECONDS
    # agy, the reap after a kill, and the probe: systemd never has to kill the run.
    assert collector.HARD_TIMEOUT_SECONDS + collector.REAP_SECONDS + collector.PROBE_BOUND_SECONDS < timeout


def test_the_collector_is_lf_stdlib_only_and_says_what_it_implements_tc2240():
    raw = (AI_DIR / "antigravity_usage_collect.py").read_bytes()
    assert b"\r" not in raw and raw.startswith(b"#!/usr/bin/env python3\n")
    imports = set(re.findall(r"^(?:import|from) (\w+)", raw.decode("utf-8"), re.M))
    assert imports <= {"json", "os", "re", "signal", "subprocess", "sys", "threading", "time",
                       "urllib"}, imports


# ═══════════════════════════════════════════════════════════════════════════
# TC-2242 / TC-2243 - the feeder's reader and the four gauges (LLR-1732, LLR-1733)
# ═══════════════════════════════════════════════════════════════════════════

class Hub(object):
    """The feeder's view of a hub: an account home, the collector's directory, agy."""

    def __init__(self, tmp_path, monkeypatch, signed_in=True, installed=True):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.state = tmp_path / "feeder-state"
        self.collector_dir = tmp_path / "collector"
        for d in (self.home, self.state, self.collector_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.file = self.collector_dir / "usage.json"
        self.agy = tmp_path / "bin" / "agy"
        self.token = self.home / CREDENTIAL
        monkeypatch.setattr(feeder, "ANTIGRAVITY_USAGE_FILE", str(self.file))
        monkeypatch.setattr(feeder, "ANTIGRAVITY_AGY", str(self.agy))
        if signed_in:
            self.sign_in()
        if installed:
            self.agy.parent.mkdir(parents=True, exist_ok=True)
            self.agy.write_text("#!/bin/sh\n", encoding="utf-8")

    def sign_in(self):
        self.token.parent.mkdir(parents=True, exist_ok=True)
        self.token.write_text("token-" + CANARY, encoding="utf-8")

    def collected(self, outcome="ok", detail="ok", usage=USAGE, observed_at=OBSERVED):
        """The file, written by the collector's OWN record and writer."""
        collector.write_result(str(self.collector_dir),
                               collector.result_record(outcome, detail, usage, observed_at))

    def env(self, **extra):
        env = {"AI_USAGE_ENABLED": "true", "AI_USAGE_USER": "108000000000000000001",
               "AI_USAGE_STATE_FILE": str(self.state / "usage-state.json"),
               "AI_USAGE_SOURCES": "antigravity", "STATE_DIRECTORY": str(self.state),
               "HOME": str(self.home), "_identity": "108000000000000000001",
               "_feed_url": "http://127.0.0.1:8787/api/feed", "PATH": os.environ.get("PATH", "")}
        env.update(extra)
        return env

    def cycle(self, now=NOW, **extra):
        env = self.env(**extra)
        rec = ts.Recorder()
        posted, failures = feeder.run_cycle(env, now=now, poster=rec)
        return env, rec, posted, failures


def test_the_observed_answer_becomes_four_gauges_keyed_on_bucket_ids_tc2243():
    readings, problems = feeder.parse_antigravity_usage(USAGE, NOW, OBSERVED)
    assert problems == []
    assert sorted(readings) == sorted(IDS.values())
    f = fractions()
    for bucket_id, key in IDS.items():
        reading = readings[key]
        assert reading.percent == pytest.approx((1 - f[bucket_id]) * 100, abs=1e-9), bucket_id
        assert reading.observed_at == OBSERVED
    assert readings["ai-usage-antigravity-weekly"].percent == pytest.approx(21.79057002067566)
    assert readings["ai-usage-antigravity-weekly"].window_end == _utc("2026-11-28T23:17:27Z")
    assert readings["ai-usage-antigravity-weekly"].window_seconds == 7 * 24 * 3600
    assert readings["ai-usage-antigravity-session"].window_end == _utc("2026-11-22T21:50:05Z")
    assert readings["ai-usage-antigravity-session"].window_seconds == 5 * 3600
    assert ARGON_GAUGE not in readings, "Argon's bucket is unknown now: ignored, not posted"


def test_ids_decide_not_names_or_group_order_tc2243():
    """Swap every display name and reverse the groups: the gauges do not move."""
    def scramble(by_id, groups):
        for group in groups:
            group["name"] = "Something Else"
            for bucket in group["buckets"]:
                bucket["name"] = "Weekly Limit Remaining"
        groups.reverse()
    readings, _ = feeder.parse_antigravity_usage(usage_with(scramble), NOW, OBSERVED)
    base, _ = feeder.parse_antigravity_usage(USAGE, NOW, OBSERVED)
    assert {k: r.percent for k, r in readings.items()} == {k: r.percent for k, r in base.items()}
    # ...and each id lands on ITS gauge: give every bucket a distinct fraction.
    distinct = {"gemini-5h": 0.9, "gemini-weekly": 0.8, "3p-5h": 0.7, "3p-weekly": 0.6}

    def mark(by_id, groups):
        for bucket_id, value in distinct.items():
            by_id[bucket_id]["remaining_fraction"] = value
    readings, _ = feeder.parse_antigravity_usage(usage_with(mark), NOW, OBSERVED)
    for bucket_id, value in distinct.items():
        assert readings[IDS[bucket_id]].percent == pytest.approx((1 - value) * 100), bucket_id


@pytest.mark.parametrize("field,value", [
    ("window", "5h"), ("window", "weekly-ish"), ("window", None),
    ("remaining_fraction", 1.5), ("remaining_fraction", -0.01), ("remaining_fraction", float("nan")),
    ("remaining_fraction", True), ("remaining_fraction", "0.5"), ("remaining_fraction", None),
    ("reset_time", "next week"), ("reset_time", None), ("reset_time", "2026-11-01T00:00:00Z"),
])
def test_a_refused_bucket_is_a_missing_reading_and_only_that_one_tc2243(field, value):
    def edit(by_id, groups):
        by_id["gemini-weekly"][field] = value
    readings, problems = feeder.parse_antigravity_usage(usage_with(edit), NOW, OBSERVED)
    assert "ai-usage-antigravity-weekly" not in readings
    assert len(readings) == 3 and len(problems) == 1 and "gemini-weekly" in problems[0]


def test_a_bucket_named_twice_is_refused_tc2243():
    def twice(by_id, groups):
        groups[1]["buckets"].append(dict(by_id["gemini-weekly"], remaining_fraction=0.1))
    readings, problems = feeder.parse_antigravity_usage(usage_with(twice), NOW, OBSERVED)
    assert "ai-usage-antigravity-weekly" not in readings and "twice" in problems[0]


def test_argons_bucket_present_or_absent_is_no_problem_but_a_required_one_is_tc2243():
    readings, problems = feeder.parse_antigravity_usage(usage_with(drop(ARGON_BUCKET)), NOW, OBSERVED)
    assert len(readings) == 4 and problems == []
    readings, problems = feeder.parse_antigravity_usage(usage_with(drop("3p-weekly")), NOW, OBSERVED)
    assert "ai-usage-antigravity3p-weekly" not in readings and "3p-weekly" in problems[0]


def test_the_two_pools_are_required_and_argon_is_not_a_gauge_tc2243():
    specs = [s for s in feeder.GAUGE_SPECS if s.source == "antigravity"]
    assert sorted(s.key for s in specs) == sorted(IDS.values())
    assert [s.key for s in specs if s.optional] == []
    assert ARGON_GAUGE not in {s.key for s in feeder.GAUGE_SPECS}
    for spec in specs:
        assert spec.icon == "\U0001FA90" and len(spec.label) <= feeder.RUNE_LIMIT
        assert spec.label.startswith("Antigravity ")


def test_an_answer_with_no_usable_bucket_is_a_failure_not_all_clear_tc2243():
    with pytest.raises(feeder.SourceFailure):
        feeder.parse_antigravity_usage({"groups": []}, NOW, OBSERVED)
    with pytest.raises(feeder.SourceFailure):
        feeder.parse_antigravity_usage({"groups": "x"}, NOW, OBSERVED)


def test_a_full_cycle_posts_the_four_gauges_at_the_collectors_stamp_tc2243(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()
    env, rec, posted, failures = hub.cycle()
    assert failures == [] and not env.get("_notes")
    bodies = rec.by_id()
    assert sorted(bodies) == sorted(IDS.values())
    assert all(fresh and ok for _key, fresh, ok in posted)
    f = fractions()
    for bucket_id, key in IDS.items():
        body = bodies[key]
        # REMAINING on the wire: exactly what agy said, as a percent.
        assert body["value"] == pytest.approx(f[bucket_id] * 100, abs=1e-9), key
        # stamped when agy read it, never with the feeder's own clock
        assert body["observed_at"] == feeder.rfc3339_utc(OBSERVED) != feeder.rfc3339_utc(NOW)
        assert body["icon"] == "\U0001FA90" and body["direction"] == "down"
    assert bodies["ai-usage-antigravity-weekly"]["window"]["kind"] == "weekly"
    assert bodies["ai-usage-antigravity-session"]["window"]["kind"] == "daily"
    # The state keeps the collector's stamp too, so a later failure reposts it honestly.
    state = json.loads((hub.state / "usage-state.json").read_text(encoding="utf-8"))
    assert state["ai-usage-antigravity-weekly"]["observed_at"] == OBSERVED
    assert "token" not in json.dumps(state).lower() and CANARY not in json.dumps(state)


def test_a_missing_bucket_posts_unavailable_never_a_fresh_0_or_100_tc2243(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected(usage=usage_with(drop("gemini-weekly")))
    env, rec, posted, failures = hub.cycle()
    body = rec.by_id()["ai-usage-antigravity-weekly"]
    assert "observed_at" not in body, "never measured: stale on arrival"
    assert dict((k, fresh) for k, fresh, _ok in posted)["ai-usage-antigravity-weekly"] is False
    assert any("gemini-weekly" in n for n in env["_notes"])
    assert failures == []
    # With history: the last REAL reading at the stamp it was true -- not a new number.
    hub2 = Hub(tmp_path / "b", monkeypatch)
    hub2.collected()
    hub2.cycle(now=NOW)
    hub2.collected(usage=usage_with(drop("gemini-weekly")), observed_at=OBSERVED + 300)
    _env, rec, posted, _f = hub2.cycle(now=NOW + 300)
    body = rec.by_id()["ai-usage-antigravity-weekly"]
    assert body["observed_at"] == feeder.rfc3339_utc(OBSERVED)
    assert body["value"] == pytest.approx(fractions()["gemini-weekly"] * 100)
    assert rec.by_id()["ai-usage-antigravity-session"]["observed_at"] == feeder.rfc3339_utc(OBSERVED + 300)


def test_argon_is_never_posted_even_when_its_bucket_or_its_old_state_is_there_tc2247(tmp_path, monkeypatch):
    """The 11-22 answer still names Argon's bucket; a hub upgraded from the five-gauge
    build still has Argon's entry in its state file. Neither brings the gauge back."""
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()
    hub.cycle()
    # An entry of exactly the shape the feeder itself stores, under Argon's key.
    state = hub.state / "usage-state.json"
    stored = json.loads(state.read_text(encoding="utf-8"))
    stored[ARGON_GAUGE] = dict(stored["ai-usage-antigravity-weekly"])
    state.write_text(json.dumps(stored), encoding="utf-8")
    hub.collected(observed_at=OBSERVED + 120)
    _env, rec, _p, failures = hub.cycle(now=NOW + 120)
    assert ARGON_GAUGE not in rec.by_id() and failures == []
    assert sorted(rec.by_id()) == sorted(IDS.values())


# ═══════════════════════════════════════════════════════════════════════════
# TC-2247 - the pools as of 2026-11-28: Argon folded into the Gemini pool, and
# the 1970 epoch as agy's "no window running" (LLR-1733)
# ═══════════════════════════════════════════════════════════════════════════

USAGE_1128 = json.loads((FIX / "usage-ok-2026-11-28.json").read_text(encoding="utf-8"))["command"]["data"]
# Read at about 17:15 UTC: the answer's own "fully refresh in 3 hours, 12 minutes"
# against gemini-5h's reset of 20:27:07Z.
OBSERVED_1128 = _utc("2026-11-28T17:15:00Z")
NOW_1128 = OBSERVED_1128 + 60
EPOCH = "1970-01-01T00:00:00Z"


def usage_1128_with(edit):
    usage = json.loads(json.dumps(USAGE_1128))
    edit({b["id"]: b for g in usage["groups"] for b in g["buckets"]}, usage["groups"])
    return usage


def test_the_11_28_answer_is_two_pools_with_argon_inside_the_gemini_one_tc2247():
    """The vendor fact this build rests on, held against the captured answer."""
    groups = {g["name"]: g for g in USAGE_1128["groups"]}
    assert sorted(groups) == ["Claude and GPT models", "Gemini Models"]
    assert "Gemini 4 Argon" in groups["Gemini Models"]["description"]
    ids = sorted(b["id"] for g in USAGE_1128["groups"] for b in g["buckets"])
    assert ids == sorted(IDS) and ARGON_BUCKET not in ids
    assert {b["reset_time"] for b in groups["Claude and GPT models"]["buckets"]} == {EPOCH}
    assert {b["remaining_fraction"] for b in groups["Claude and GPT models"]["buckets"]} == {1}


def test_an_unused_pool_reads_full_in_a_window_starting_at_the_stamp_tc2247():
    readings, problems = feeder.parse_antigravity_usage(USAGE_1128, NOW_1128, OBSERVED_1128)
    assert problems == [] and sorted(readings) == sorted(IDS.values())
    for key, length in (("ai-usage-antigravity3p-weekly", 7 * 24 * 3600),
                        ("ai-usage-antigravity3p-session", 5 * 3600)):
        assert readings[key].percent == 0.0
        assert readings[key].window_end == OBSERVED_1128 + length and readings[key].window_seconds == length
        assert readings[key].observed_at == OBSERVED_1128
    # The used pool keeps the vendor's own reset, untouched by the rule.
    assert readings["ai-usage-antigravity-weekly"].window_end == _utc("2026-12-03T17:03:42Z")
    assert readings["ai-usage-antigravity-session"].window_end == _utc("2026-11-28T20:27:07Z")


def test_the_not_started_window_never_starts_after_now_tc2247():
    """A stamp up to the skew ahead of now is accepted as an identity, never as a time."""
    ahead = NOW_1128 + 30
    readings, problems = feeder.parse_antigravity_usage(USAGE_1128, NOW_1128, ahead)
    assert problems == []
    assert readings["ai-usage-antigravity3p-weekly"].window_end == NOW_1128 + 7 * 24 * 3600
    assert readings["ai-usage-antigravity3p-weekly"].observed_at == ahead


@pytest.mark.parametrize("fraction", [0.99, 0.0, 0.5])
def test_the_epoch_with_quota_spent_is_refused_not_guessed_tc2247(fraction):
    def spend(by_id, groups):
        by_id["3p-weekly"]["remaining_fraction"] = fraction
    readings, problems = feeder.parse_antigravity_usage(usage_1128_with(spend), NOW_1128, OBSERVED_1128)
    assert "ai-usage-antigravity3p-weekly" not in readings and len(readings) == 3
    assert len(problems) == 1 and "3p-weekly" in problems[0] and "1970" in problems[0]


def test_any_other_past_reset_is_still_a_replay_tc2247():
    """Only the epoch itself means "not started"; a real date in the past stays refused."""
    def stale(by_id, groups):
        by_id["3p-weekly"]["reset_time"] = "1970-01-01T00:00:01Z"
        by_id["3p-5h"]["reset_time"] = "2026-11-28T00:00:00Z"
    readings, problems = feeder.parse_antigravity_usage(usage_1128_with(stale), NOW_1128, OBSERVED_1128)
    assert sorted(readings) == ["ai-usage-antigravity-session", "ai-usage-antigravity-weekly"]
    assert len(problems) == 2 and all("already past" in p for p in problems), problems


def test_a_full_cycle_posts_the_unused_pool_live_and_full_tc2247(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected(usage=USAGE_1128, observed_at=OBSERVED_1128)
    env, rec, posted, failures = hub.cycle(now=NOW_1128)
    assert failures == [] and not env.get("_notes")
    assert all(fresh and ok for _key, fresh, ok in posted)
    body = rec.by_id()["ai-usage-antigravity3p-weekly"]
    assert body["value"] == 100.0 and body["observed_at"] == feeder.rfc3339_utc(OBSERVED_1128)
    assert body["window"] == {"start": feeder.rfc3339_utc(OBSERVED_1128),
                              "end": feeder.rfc3339_utc(OBSERVED_1128 + 7 * 24 * 3600), "kind": "weekly"}
    assert rec.by_id()["ai-usage-antigravity3p-session"]["window"]["kind"] == "daily"


def test_never_signed_in_is_login_owed_and_quiet_tc2242(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch, signed_in=False)
    env, rec, posted, failures = hub.cycle()
    assert failures == [] and len(env["_notes"]) == 1 and "login owed" in env["_notes"][0]
    assert posted and all(fresh is False for _k, fresh, _ok in posted)
    assert all("observed_at" not in b for b in rec.bodies)


def test_not_installed_yet_is_quiet_and_names_the_provisioner_key_tc2242(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch, installed=False)
    clis = tmp_path / "clis"
    clis.mkdir()
    (clis / "state.json").write_text(json.dumps({"clis": {"agy": {"pending": {"reason": "download in progress"}}}}),
                                     encoding="utf-8")
    env, _rec, _p, failures = hub.cycle(AI_CLIS_STATE_DIR=str(clis))
    assert failures == []
    assert "antigravity: not installed yet (provisioning: download in progress)" in env["_notes"]


def test_signed_in_but_never_collected_is_a_loud_failure_tc2242(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    _env, _rec, posted, failures = hub.cycle()
    assert any("collector has written no reading" in f for f in failures), failures
    assert all(fresh is False for _k, fresh, _ok in posted)


@pytest.mark.parametrize("label,setup,words", [
    ("collector error", dict(outcome="error", detail="timeout"), "last run failed"),
    ("stale", dict(observed_at=NOW - feeder.ANTIGRAVITY_MAX_AGE_SECONDS - 1), "old"),
    ("future", dict(observed_at=NOW + feeder.MAX_CLOCK_SKEW_SECONDS + 5), "future"),
    ("stale auth", dict(outcome="auth", detail="auth-answer",
                        observed_at=NOW - feeder.ANTIGRAVITY_MAX_AGE_SECONDS - 1), "old"),
])
def test_an_error_or_an_old_file_is_a_plain_failure_not_auth_tc2242(tmp_path, monkeypatch, label, setup, words):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected(**setup)
    env, rec, posted, failures = hub.cycle()
    assert any(words in f for f in failures), failures
    assert not any("authentication failure" in f for f in failures), failures
    assert all(fresh is False for _k, fresh, _ok in posted)


@pytest.mark.parametrize("raw", [b"not json", b"[]", json.dumps({"schema": 2}).encode(),
                                 json.dumps({"schema": 1, "observed_at": "now", "outcome": "ok"}).encode(),
                                 json.dumps({"schema": 1, "observed_at": OBSERVED, "outcome": "maybe"}).encode(),
                                 b"{" + b" " * (300 * 1024) + b"}"],
                         ids=["text", "list", "schema-2", "stamp-text", "outcome-unknown", "oversized"])
def test_a_malformed_file_is_a_plain_failure_tc2242(tmp_path, monkeypatch, raw):
    hub = Hub(tmp_path, monkeypatch)
    hub.file.write_bytes(raw)
    _env, _rec, posted, failures = hub.cycle()
    assert failures and not any("authentication failure" in f for f in failures), failures
    assert all(fresh is False for _k, fresh, _ok in posted)


# ---- fix round 1: a dead login is counted per collector OBSERVATION, not per read ----

PERIOD = feeder.ANTIGRAVITY_COLLECT_PERIOD_SECONDS
RUNS = {"auth": dict(outcome="auth", detail="auth-answer"), "ok": dict(),
        "error": dict(outcome="error", detail="timeout")}


def schedule_entry(hub):
    state = json.loads((hub.state / "usage-state.json").read_text(encoding="utf-8"))
    return state["__schedule__"]["antigravity"]


def confirmed(failures):
    return any("authentication failure" in f and "CONFIRMED" in f for f in failures)


def run_collector(hub, outcomes, start, reads=5):
    """The collector writes one observation per period (outcomes[i] at start + i x period);
    the feeder reads every minute in between, as on the hub. -> [(run index, now, rec, failures)]"""
    log = []
    for i, outcome in enumerate(outcomes):
        stamp = start + i * PERIOD
        hub.collected(observed_at=stamp, **RUNS[outcome])
        for k in range(reads):
            now = stamp + 30 + 60 * k
            _env, rec, _p, failures = hub.cycle(now=now)
            log.append((i, now, rec, failures))
    return log


def primed(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()
    hub.cycle(now=NOW)                                     # a real reading first
    return hub, NOW + 60


def test_one_auth_observation_reread_for_20_minutes_never_confirms_tc2242(tmp_path, monkeypatch):
    """(a) The defect: the feeder re-read ONE agy run every minute and counted each read."""
    hub, start = primed(tmp_path, monkeypatch)
    hub.collected(observed_at=start, **RUNS["auth"])
    seen = []
    for k in range(20):
        _env, rec, _p, failures = hub.cycle(now=start + 30 + 60 * k)
        assert not confirmed(failures), (k, failures)
        seen.append(schedule_entry(hub).get("auth_attempts"))
        if k < 15:      # inside the freshness bound the stored reading stays, at its own stamp
            assert rec.by_id()["ai-usage-antigravity-weekly"]["observed_at"] == feeder.rfc3339_utc(OBSERVED)
    assert set(seen) == {1}, seen
    assert schedule_entry(hub)["observed_last"] == start


def test_three_observations_inside_900s_do_not_confirm_a_fourth_at_900s_does_tc2242(tmp_path, monkeypatch):
    """(b) 3 consecutive distinct auth observations AND >= 900 s between the first and the latest."""
    hub, start = primed(tmp_path, monkeypatch)
    log = run_collector(hub, ["auth", "auth", "auth", "auth"], start)
    for run, now, rec, failures in log:
        assert confirmed(failures) == (run == 3), (run, now, failures)
    entry = schedule_entry(hub)
    assert (entry["auth_attempts"], entry["auth_since"], entry["auth_last"]) == (4, start, start + 3 * PERIOD)
    assert entry["auth_observed"] is True
    assert all("observed_at" not in b for b in log[-1][2].bodies)
    # Both constants are load-bearing: three observations that DO span 900 s confirm.
    hub2, start2 = primed(tmp_path / "b", monkeypatch)
    for i, stamp in enumerate((start2, start2 + 450, start2 + 900)):
        hub2.collected(observed_at=stamp, **RUNS["auth"])
        _env, _rec, _p, failures = hub2.cycle(now=stamp + 30)
        assert confirmed(failures) == (i == 2), (i, failures)


def test_any_other_observation_restarts_the_streak_tc2242(tmp_path, monkeypatch):
    """(c) auth, error, auth, auth, auth: the error ends the first streak; the second
    confirms only at its own 3 observations over 900 s (the 6th run)."""
    hub, start = primed(tmp_path, monkeypatch)
    log = run_collector(hub, ["auth", "error", "auth", "auth", "auth", "auth"], start)
    for run, now, rec, failures in log:
        assert confirmed(failures) == (run == 5), (run, now, failures)
    entry = schedule_entry(hub)
    assert entry["auth_since"] == start + 2 * PERIOD and entry["auth_attempts"] == 4
    # an "ok" in the middle does the same
    hub2, start2 = primed(tmp_path / "b", monkeypatch)
    log = run_collector(hub2, ["auth", "auth", "auth", "ok", "auth", "auth", "auth"], start2)
    assert not any(confirmed(f) for _r, _n, _rec, f in log)


def test_the_last_counted_observation_survives_a_feeder_restart_tc2242(tmp_path, monkeypatch):
    """(d) The unit is a one-shot: the counted stamp lives in the state file, so a NEW
    process (a fresh copy of the module, nothing in memory) does not count it again."""
    hub, start = primed(tmp_path, monkeypatch)
    hub.collected(observed_at=start, **RUNS["auth"])
    hub.cycle(now=start + 30)
    assert schedule_entry(hub)["observed_last"] == start and schedule_entry(hub)["auth_attempts"] == 1
    fresh = _load("ai_usage_feeder_restarted", AI_DIR / "ai_usage_feeder.py")
    monkeypatch.setattr(fresh, "ANTIGRAVITY_USAGE_FILE", str(hub.file))
    monkeypatch.setattr(fresh, "ANTIGRAVITY_AGY", str(hub.agy))
    for k in range(1, 4):
        fresh.run_cycle(hub.env(), now=start + 30 + 60 * k, poster=ts.Recorder())
    entry = schedule_entry(hub)
    assert entry["auth_attempts"] == 1 and entry["observed_last"] == start
    # ...and a schedule entry whose observed_last is corrupt is dropped whole, never repaired
    assert fresh.validate_schedule({"antigravity": dict(entry, observed_last="soon")},
                                   fresh.SOURCE_READERS, start + 300) == {}


def test_an_ok_observation_clears_everything_and_restores_the_readings_tc2242(tmp_path, monkeypatch):
    """(e) After a confirmed dead login, one good run: no auth history, live gauges again."""
    hub, start = primed(tmp_path, monkeypatch)
    log = run_collector(hub, ["auth", "auth", "auth", "auth"], start)
    assert confirmed(log[-1][3])
    ok_at = start + 4 * PERIOD
    hub.collected(observed_at=ok_at)
    _env, rec, posted, failures = hub.cycle(now=ok_at + 30)
    assert failures == []
    entry = schedule_entry(hub)
    assert not [k for k in entry if k.startswith("auth_")], entry
    assert entry["observed_last"] == ok_at
    assert all(b["observed_at"] == feeder.rfc3339_utc(ok_at) for b in rec.bodies)
    assert all(fresh for _k, fresh, _ok in posted)
    state = json.loads((hub.state / "usage-state.json").read_text(encoding="utf-8"))
    assert state["ai-usage-antigravity-weekly"]["observed_at"] == ok_at
    assert not [k for k, v in state.items() if isinstance(v, dict) and v.get("auth_failed")]


def test_auth_from_the_collector_greys_the_rings_once_confirmed_tc2242(tmp_path, monkeypatch):
    hub, start = primed(tmp_path, monkeypatch)
    log = run_collector(hub, ["auth", "auth", "auth", "auth"], start)
    lines = [f for _r, _n, _rec, fs in log for f in fs if "authentication failure" in f]
    said = [f for _r, _n, _rec, fs in log for f in fs]
    first = log[0][2]
    # Not yet confirmed: the last real reading stays at the stamp it was true.
    assert first.by_id()["ai-usage-antigravity-weekly"]["observed_at"] == feeder.rfc3339_utc(OBSERVED)
    assert lines[0].startswith("antigravity: authentication failure, attempt 1")
    assert "(3 distinct observations over 900s)" in lines[0]
    assert "CONFIRMED" not in lines[0] and "CONFIRMED" in lines[-1]
    # Confirmed: every gauge of the source carries the never-measured body.
    rec = log[-1][2]
    assert len(rec.bodies) == 4 and all("observed_at" not in b for b in rec.bodies), rec.bodies
    # What the journal says is the collector's fixed wording, and nothing agy printed.
    assert any("agy reports the sign-in is not valid (%s)" % collector.DETAILS["auth-answer"] in f
               for f in said), said


def test_the_removed_login_keeps_the_house_rule_counted_per_feeder_read_tc2242(tmp_path, monkeypatch):
    """The definitive sign (the drill): two of the feeder's own lstat observations over 600 s."""
    hub, start = primed(tmp_path, monkeypatch)
    hub.token.unlink()
    states = []
    for k in range(12):
        _env, _rec, _p, failures = hub.cycle(now=start + 60 * k)
        states.append(confirmed(failures))
    assert states.index(True) == 10, states            # 600 s after the first read that saw it
    assert "auth_observed" not in schedule_entry(hub)


def test_a_stamp_just_ahead_of_the_clock_is_clamped_as_a_time_kept_as_an_identity_tc2242(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected(observed_at=NOW + 120)
    _env, rec, _p, failures = hub.cycle(now=NOW)
    assert failures == []
    # As a TIME (the wire, the state file) it is clamped to the feeder's clock...
    assert all(b["observed_at"] == feeder.rfc3339_utc(NOW) for b in rec.bodies)
    state = json.loads((hub.state / "usage-state.json").read_text(encoding="utf-8"))
    assert state["ai-usage-antigravity-weekly"]["observed_at"] == NOW
    # ...as the observation's IDENTITY it is kept exactly as the collector wrote it.
    assert schedule_entry(hub)["observed_last"] == NOW + 120


def test_a_future_stamped_auth_run_reread_every_minute_counts_once_tc2242(tmp_path, monkeypatch):
    """Fix round 2 (Sol): an identity clamped to the clock grew with every read, so one
    run stamped ahead of the clock was counted on every minute's read and two real runs
    confirmed. Auth at T, then one auth run stamped T+900 first read at T+600."""
    hub, start = primed(tmp_path, monkeypatch)
    hub.collected(observed_at=start, **RUNS["auth"])
    hub.cycle(now=start + 30)
    ahead = start + 900
    hub.collected(observed_at=ahead, **RUNS["auth"])
    for k in range(10):                     # T+600 .. T+1140: across the whole skew window and past it
        _env, _rec, _p, failures = hub.cycle(now=start + 600 + 60 * k)
        assert not confirmed(failures), (k, failures)
        entry = schedule_entry(hub)
        assert entry["auth_attempts"] == 2, (k, entry)
        assert entry["observed_last"] == ahead
        assert entry["auth_last"] == start + 600, "the span uses the stamp clamped at its first read"
    # The span never ends after the history's own last attempt, so the entry stays valid.
    assert feeder.validate_schedule({"antigravity": schedule_entry(hub)}, feeder.SOURCE_READERS,
                                    start + 1140)["antigravity"]["auth_attempts"] == 2


def test_an_ok_run_stamped_ahead_is_not_reread_as_new_either_tc2242(tmp_path, monkeypatch):
    hub, start = primed(tmp_path, monkeypatch)
    hub.collected(observed_at=start + 240)
    for k in range(5):
        hub.cycle(now=start + 60 * k)
        assert schedule_entry(hub)["observed_last"] == start + 240


def test_the_freshness_bound_reads_a_file_at_its_edge_and_refuses_one_second_past_tc2242(tmp_path, monkeypatch):
    edge = OBSERVED + feeder.ANTIGRAVITY_MAX_AGE_SECONDS
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()
    _env, rec, posted, failures = hub.cycle(now=edge)
    assert failures == [] and len(rec.bodies) == 4 and all(fresh for _k, fresh, _ok in posted)
    hub2 = Hub(tmp_path / "b", monkeypatch)
    hub2.collected()
    _env, rec, posted, failures = hub2.cycle(now=edge + 1)
    assert any("old (more than %ds)" % feeder.ANTIGRAVITY_MAX_AGE_SECONDS in f for f in failures), failures
    assert not any(fresh for _k, fresh, _ok in posted)


def test_the_login_moved_aside_is_an_authentication_failure_tc2242(tmp_path, monkeypatch):
    """The Owner's dead-login drill: the collector's own gate then SKIPS agy, so the
    feeder is the only place the removal can be seen."""
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()
    hub.token.unlink()
    _env, _rec, _p, failures = hub.cycle()
    assert any("the sign-in at %s is gone" % hub.token in f for f in failures), failures
    assert any(f.startswith("antigravity: authentication failure, attempt 1") for f in failures), failures
    assert CANARY not in " ".join(failures)


def test_the_feeder_never_runs_agy_and_never_opens_the_login_tc2242(tmp_path, monkeypatch):
    hub = Hub(tmp_path, monkeypatch)
    hub.collected()

    def forbidden(*a, **k):
        raise AssertionError("the feeder started a process: %r" % (a[:1],))

    monkeypatch.setattr(feeder.subprocess, "Popen", forbidden)
    monkeypatch.setattr(feeder.subprocess, "run", forbidden)
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    readings = feeder.read_antigravity(hub.env(_now=NOW))
    assert len(readings) == 4
    assert not [p for p in opened if "antigravity-oauth-token" in p], opened


def test_the_stale_bound_is_three_collector_periods_and_the_timer_says_so_tc2241():
    secs = _sections((AI_DIR / "homehub-antigravity-usage.timer").read_text(encoding="utf-8"))["Timer"]
    timer = dict(l.split("=", 1) for l in secs)
    period = _seconds(timer["OnUnitActiveSec"])
    assert period == feeder.ANTIGRAVITY_COLLECT_PERIOD_SECONDS == 300
    worst = period + _seconds(timer["RandomizedDelaySec"]) + _seconds(timer["AccuracySec"]) \
        + collector.HARD_TIMEOUT_SECONDS
    # one missed run is not news; the bound is about three periods, never a day
    assert 2 * worst <= feeder.ANTIGRAVITY_MAX_AGE_SECONDS <= 4 * period
    # and agy does not run every minute
    assert period >= 5 * 60


# ═══════════════════════════════════════════════════════════════════════════
# TC-2241 - the collector's unit, timer and setup (LLR-1731)
# ═══════════════════════════════════════════════════════════════════════════

def _sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1]
            out.setdefault(cur, [])
        elif cur is not None:
            out[cur].append(line)
    return out


def _seconds(value):
    m = re.fullmatch(r"(\d+)(s|min)?", value.strip())
    assert m, value
    return int(m.group(1)) * (60 if m.group(2) == "min" else 1)


# The usage feeder's sandbox, the reference (plan: "every hardening property of
# homehub-ai-usage.service").
HARDENING = ("NoNewPrivileges", "ProtectHome", "ProtectSystem", "PrivateTmp", "PrivateDevices",
             "ProtectKernelTunables", "ProtectKernelModules", "ProtectControlGroups", "RestrictSUIDSGID",
             "RestrictNamespaces", "LockPersonality", "CapabilityBoundingSet", "AmbientCapabilities",
             "SystemCallFilter", "SystemCallErrorNumber", "UMask", "StateDirectoryMode")


def test_the_collector_unit_keeps_every_line_of_the_feeders_hardening_tc2241():
    feeder_unit = _sections((AI_DIR / "homehub-ai-usage.service").read_text(encoding="utf-8"))["Service"]
    unit = _sections((AI_DIR / "homehub-antigravity-usage.service").read_text(encoding="utf-8"))
    service = unit["Service"]
    for key in HARDENING:
        want = [l for l in feeder_unit if l.startswith(key + "=")]
        got = [l for l in service if l.startswith(key + "=")]
        assert want and got == want, (key, want, got)
    assert "StateDirectory=homehub-ai-antigravity" in service
    assert "WorkingDirectory=/var/lib/homehub-ai-antigravity" in service
    for line in ("Environment=AGY_CLI_DISABLE_AUTO_UPDATE=true", "Environment=AGY_CLI_HIDE_ACCOUNT_INFO=true",
                 "Environment=PATH=/usr/local/bin:/usr/bin:/bin", "Type=oneshot", "Restart=no"):
        assert line in service, line
    # The account, HOME and the ONE writable home path come from the drop-in only.
    assert not [l for l in service if l.startswith(("User=", "Group=", "ReadWritePaths=", "EnvironmentFile="))]
    # The CLI gate: one ExecCondition, in [Service], and no Condition*=| anywhere.
    gates = [l for l in service if l.startswith("ExecCondition=")]
    assert gates == ["ExecCondition=+/bin/sh -c '[ -e \"$$1\" ] || [ -L \"$$1\" ]' gate /usr/local/bin/agy"]
    assert not [l for sec in unit.values() for l in sec if l.startswith("Condition")]
    assert [l for l in service if l.startswith("ExecStart=")] == [
        "ExecStart=/usr/bin/python3 /opt/homehub/stack/ai-usage/antigravity_usage_collect.py"]
    assert collector.DEFAULT_STATE_DIR == "/var/lib/homehub-ai-antigravity"
    assert feeder.ANTIGRAVITY_USAGE_FILE == collector.DEFAULT_STATE_DIR + "/" + collector.RESULT_NAME


def test_the_units_are_lf_and_the_timer_is_installed_not_the_service_tc2241():
    for name in ("homehub-antigravity-usage.service", "homehub-antigravity-usage.timer"):
        assert b"\r" not in (AI_DIR / name).read_bytes(), name
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read_string((AI_DIR / "homehub-antigravity-usage.timer").read_text(encoding="utf-8"))
    assert parser["Install"]["WantedBy"] == "timers.target"


def test_setup_installs_the_collector_for_the_source_and_removes_it_without_tc2241(tmp_path):
    sandbox_state = (tmp_path / "sandbox" / "var-lib-antigravity").as_posix()
    done, units, calls = ts.run_setup(tmp_path, "claude,codex,antigravity,opencode",
                                      extra_env={"AI_USAGE_ANTIGRAVITY_STATE_DIR": sandbox_state,
                                                 "AI_CLI_SKIP_STATUS": "1"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert (units / "homehub-antigravity-usage.service").read_bytes() == \
        (AI_DIR / "homehub-antigravity-usage.service").read_bytes()
    assert (units / "homehub-antigravity-usage.timer").exists()
    dropin = _sections((units / "homehub-antigravity-usage.service.d" / "10-account.conf").read_text(encoding="utf-8"))
    service = dropin["Service"]
    assert "User=homehub-ai" in service and "Group=homehub-ai" in service
    assert "Environment=HOME=/home/homehub-ai" in service
    assert [l for l in service if l.startswith("ReadWritePaths=")] == ["ReadWritePaths=-/home/homehub-ai/.gemini"]
    gates = [l for l in service if l.startswith("ExecCondition=")]
    assert len(gates) == 1 and gates[0].endswith(" gate /home/homehub-ai/" + CREDENTIAL), gates
    assert gates[0].startswith("ExecCondition=+/bin/sh -c ")
    assert "enable --now homehub-antigravity-usage.timer" in calls
    assert not [c for c in calls if "homehub-antigravity-usage.service" in c and c.startswith("enable")]
    assert Path(sandbox_state).is_dir(), "the sign-in's working directory exists before any run"
    # The Gemini keeper is NOT part of this source (D5: Gemini is a separate, retiring source).
    assert not (units / "homehub-gemini-refresh.timer").exists()
    # Dropping the source takes the collector with it.
    done, units, calls = ts.run_setup(tmp_path, "claude,codex,opencode",
                                      extra_env={"AI_USAGE_ANTIGRAVITY_STATE_DIR": sandbox_state,
                                                 "AI_CLI_SKIP_STATUS": "1"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (units / "homehub-antigravity-usage.service").exists()
    assert not (units / "homehub-antigravity-usage.timer").exists()
    assert not (units / "homehub-antigravity-usage.service.d").exists()
    assert "disable --now homehub-antigravity-usage.timer" in calls


def test_a_box_that_never_named_the_source_gets_nothing_of_it_tc2241(tmp_path):
    done, units, calls = ts.run_setup(tmp_path, "codex,claude,opencode", extra_env={"AI_CLI_SKIP_STATUS": "1"})
    assert done.returncode == 0, done.stdout + done.stderr
    assert not list(units.glob("homehub-antigravity-usage*"))
    assert not [c for c in calls if c.startswith("enable") and "antigravity" in c]


# ═══════════════════════════════════════════════════════════════════════════
# TC-2245 - the status step knows the source and its CLI (LLR-1735)
# ═══════════════════════════════════════════════════════════════════════════

def _antigravity_box(tmp_path, installed=True):
    status = json.loads(json.dumps(ti.ALL_INSTALLED))
    status["clis"]["agy"] = {"installed": installed, "identity": "agy-id" if installed else None,
                             "version": "1.5.14" if installed else None,
                             "link_target": "/usr/local/bin/agy" if installed else None,
                             "activation_state": "committed" if installed else None,
                             "pending_reason": None if installed else "download in progress"}
    if not installed:
        status["provisioning"] = "incomplete"
    return ti.Box(tmp_path, ti.USAGE_ENV + ["AI_USAGE_SOURCES=antigravity", "AI_USAGE_USER_ACCOUNT=alice"],
                  status=status)


def test_status_owes_the_antigravity_login_with_the_agy_recipe_tc2245(tmp_path):
    box = _antigravity_box(tmp_path)
    out = ti._status(box)
    assert "login antigravity: login owed" in out
    assert "LOGINS OWED: antigravity (login owed)" in out
    assert "AGY_CLI_DISABLE_AUTO_UPDATE=true AGY_CLI_HIDE_ACCOUNT_INFO=true" in out
    assert "cd /var/lib/homehub-ai-antigravity 2>/dev/null || cd ~; exec /usr/local/bin/agy" in out
    assert "agy 1.5.14: installed, operation not yet verified" in out


def test_status_verifies_antigravity_through_any_of_its_three_providers_tc2245(tmp_path):
    box = _antigravity_box(tmp_path)
    box.cred("alice", CREDENTIAL, "token-" + CANARY)
    out = ti._status(box)
    assert "login antigravity: credential present (not verified)" in out and CANARY not in out
    box.journal({"gauges": [("ai-usage-antigravity3p-weekly", "live"),
                            ("ai-usage-antigravity-weekly", "UNAVAILABLE")]})
    out = ti._status(box)
    assert "login antigravity: verified" in out and "agy 1.5.14: consumer operation verified" in out
    assert "LOGINS OWED: none" in out


def test_status_says_agy_is_being_provisioned_tc2245(tmp_path):
    out = ti._status(_antigravity_box(tmp_path, installed=False))
    assert "agy: being provisioned (download in progress)" in out
