#!/usr/bin/env python3
"""Read Antigravity's usage with `agy` once, and leave the answer in one file.

ONE RESPONSIBILITY: run `agy -p /usage --output-format json`, sort the answer
into ok / auth / error, and write

    {"schema": 1, "observed_at": <epoch>, "outcome": "ok" | "auth" | "error",
     "detail": <one of DETAILS>, "usage": <agy's command.data> | null}

atomically (temp file, rename, mode 0600) to <state directory>/usage.json.
It posts nothing and decides nothing about gauges: ai_usage_feeder.py
`read_antigravity` reads that file every minute and does both.

WHY A PROCESS OF ITS OWN, IN A UNIT OF ITS OWN (homehub-antigravity-usage.service).
`agy` writes its own state -- and, when it refreshes the login, its token --
under ~/.gemini. The usage feeder runs with ProtectHome=read-only and a
one-path write allow-list, and SR-021 says it never touches a Google token. So
the one program that may write ~/.gemini is this one, in a unit granted exactly
that directory and its own StateDirectory. Same split as the Gemini keeper,
with one unit instead of two: the collector here IS the keeper.

WHAT IS NEVER COPIED. On a dead login agy prints, on stderr, a fresh Google
OAuth URL carrying a `state` -- a live sign-in link for this account. Nothing
agy prints on stderr is ever written, logged or returned: stderr is SEARCHED
for one fixed line ("Authentication required") and dropped. Every outcome is
reported as one of the fixed strings in DETAILS. stdout is parsed as JSON and
only `command.data` is kept (the account is hidden from it as well:
AGY_CLI_HIDE_ACCOUNT_INFO=true). The token file is never opened, read or named
in anything this program prints.

MEASURED (HomeHub docs/ANTIGRAVITY_RINGS_PLAN_2026-11-22.md, phase 0, agy 1.5.14
on the hub): a signed-in read takes about 3 s and spends 0 tokens; a dead login
waits agy's OWN 60 s for an OAuth code -- it ignores --print-timeout -- then
exits 1 with {"status":"ERROR","error":"authentication failed or timed out"}.
HARD_TIMEOUT_SECONDS sits above that wait, so a dead login is classified from
agy's own answer rather than killed as a hang.

AN "auth" ANSWER IS CHECKED AGAINST GOOGLE BEFORE IT IS WRITTEN (fix round 2).
What agy prints when Google's sign-in service or the network fails during a
token refresh is unmeasured and may read exactly like a dead login. So when the
answer classifies as "auth", one unauthenticated GET goes to Google's OAuth
token endpoint (PROBE_URL; no credential, no body, nothing of its answer kept):
unreachable (DNS, connect, TLS, a timeout) or a 5xx makes the run an "error",
because then agy could not have refreshed whatever the state of the login; any
other HTTP answer (a bare GET there gets 400 or 405) keeps "auth". What stays
ambiguous -- Google answering but agy failing for a transient reason of its own
-- is bounded by the feeder's streak rule (OBSERVED_AUTH_CONFIRM_*).

Exit: 0 ok; 4 auth (the login is dead: the Gemini keeper's DEAD LOGIN code);
1 error; 2 the result could not be written. A non-zero exit marks this run
failed in systemd's eyes, which is right; the feeder still reads the file.

Implements: SR-197, LLR-1730
"""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

AGY = "/usr/local/bin/agy"
DEFAULT_STATE_DIR = "/var/lib/homehub-ai-antigravity"
RESULT_NAME = "usage.json"
SCHEMA = 1
# Above agy's own 60 s wait for an OAuth code (which ignores --print-timeout),
# so a dead login ends in agy's answer, not in our kill. The whole run -- this,
# the reap after a kill, and the probe's own bound -- stays below the unit's
# TimeoutStartSec=150 (90 + 5 + 15 = 110), so systemd never has to kill us
# first; tests/test_antigravity_usage.py holds the sum to the unit's line.
HARD_TIMEOUT_SECONDS = 90
REAP_SECONDS = 5
# The reachability probe (see the header): Google's OAuth token endpoint, which
# agy's refresh needs. Each socket operation is bounded by PROBE_TIMEOUT_SECONDS;
# the whole probe, name resolution included (which a socket timeout does not
# bound), by PROBE_BOUND_SECONDS.
PROBE_URL = "https://oauth2.googleapis.com/token"
PROBE_TIMEOUT_SECONDS = 10
PROBE_BOUND_SECONDS = 15
# A /usage answer is about 2.5 KB. Anything near this is not a usage answer.
MAX_ANSWER_BYTES = 1024 * 1024
# The only PATH agy gets: the provisioner's link and the system's own tools.
CHILD_PATH = "/usr/local/bin:/usr/bin:/bin"
# The two agy controls, forced whatever the unit says (defence in depth: the
# unit sets them too). No self-update on a box whose binary is pinned by hash;
# no account name or e-mail in the answer.
CHILD_CONTROLS = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true", "AGY_CLI_HIDE_ACCOUNT_INFO": "true"}

# EVERY string this program can put in its file or its journal line. Fixed, so
# nothing agy (or Google) chose can travel through them.
DETAILS = {
    "ok": "usage read",
    "auth-answer": "agy answered ERROR: authentication failed or timed out",
    "auth-prompt": "agy asked for an interactive sign-in",
    "launch": "agy could not be started",
    "timeout": "agy did not finish within %d s" % HARD_TIMEOUT_SECONDS,
    "no-json": "agy printed no JSON answer",
    "too-large": "agy's answer was larger than %d bytes" % MAX_ANSWER_BYTES,
    "exit": "agy exited non-zero without an authentication error",
    "status": "agy answered a status other than SUCCESS",
    "shape": "agy's answer carries no command.data.groups list",
    "auth-endpoint-unreachable": "auth answer while Google's sign-in endpoint was unreachable",
    "auth-endpoint-failing": "auth answer while Google's sign-in endpoint answered 5xx",
}
OUTCOME_EXIT = {"ok": 0, "auth": 4, "error": 1}

# The line agy prints on stderr when it has no usable login (observed 2026-11-22).
# Searched for, never copied.
AUTH_PROMPT = re.compile(r"(?m)^\s*Authentication required\b")


def agy_argv(agy=AGY):
    """The one command this program runs. `/usage` costs no tokens (measured)."""
    return [agy, "-p", "/usage", "--output-format", "json", "--print-timeout", "60s"]


def child_env(environ=None):
    """The unit's environment with PATH narrowed and the two controls forced.

    The unit's own environment is kept otherwise (HOME, USER, LANG...): it is
    already systemd's minimal set, and it is the environment phase 0 proved."""
    env = dict(os.environ if environ is None else environ)
    env["PATH"] = CHILD_PATH
    env.update(CHILD_CONTROLS)
    return env


def run_agy(argv, timeout=HARD_TIMEOUT_SECONDS, env=None):
    """Run agy with stdin at /dev/null. Returns (returncode|None, stdout, stderr, why).

    `why` is None when agy finished, else "launch" or "timeout". stdout and
    stderr are bytes and stay inside this process. On a timeout the WHOLE
    process group is killed (agy is started as a session leader), so nothing
    it spawned outlives the unit's run -- systemd would reap it at the end of
    the unit, but a hand run has no such janitor."""
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env,
                                 start_new_session=(os.name == "posix"))
    except OSError:
        return None, b"", b"", "launch"
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(child)
        try:
            out, err = child.communicate(timeout=REAP_SECONDS)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            out, err = b"", b""
        return None, out or b"", err or b"", "timeout"
    return child.returncode, out or b"", err or b"", None


def kill_tree(child):
    """SIGKILL the child's process group (it leads one), else the child alone."""
    pid = getattr(child, "pid", None)
    if isinstance(pid, int) and pid > 0 and hasattr(os, "killpg"):
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
                return
        except OSError:
            pass
    try:
        child.kill()
    except OSError:
        pass


def parse_answer(stdout):
    """agy's JSON answer as a dict, or None. Pure.

    The answer is one line of JSON (observed for both outcomes). Should agy
    ever print something before it, the LAST line that is a JSON object is
    taken, because the answer is what agy prints when it is done."""
    text = stdout.decode("utf-8", "replace").strip()
    if not text:
        return None
    candidates = [text] + [line.strip() for line in reversed(text.splitlines())]
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            doc = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


def usage_data(doc):
    """`command.data` when it has a `groups` list, else None. Pure."""
    command = doc.get("command") if isinstance(doc, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        return data
    return None


def classify(returncode, stdout, stderr, why):
    """(outcome, detail key, usage | None) for one agy run. Pure.

    Contract:
      Inputs:  what `run_agy` returned.
      Outputs: outcome "ok" only for exit 0 AND status "SUCCESS" AND a
               command.data.groups list; "auth" for status "ERROR" with an
               error that mentions authentication, or the stderr sign-in line
               (whichever comes, including on a timeout); "error" otherwise.
               The detail is a KEY of DETAILS, never text from agy.

    AUTH IS DECIDED BEFORE "ok" IS CONSIDERED, and from agy's own words only:
    a non-zero exit, a timeout or a parse failure without one of the two auth
    signs is an "error", because greying a ring for a network blip would teach
    the household that grey means nothing.

    "auth" HERE IS A CLASSIFICATION, NOT A VERDICT. The only authentication
    answer MEASURED is the no-login case (2026-11-22: "authentication failed or
    timed out" plus the sign-in prompt on stderr). What agy prints when the
    network or Google's OAuth fails DURING A TOKEN REFRESH is UNMEASURED and may
    be identical. So one "auth" run proves nothing on its own: the feeder greys
    the rings only after OBSERVED_AUTH_CONFIRM_OBSERVATIONS consecutive distinct
    "auth" runs spanning OBSERVED_AUTH_CONFIRM_SECONDS (ai_usage_feeder.py), and
    any "ok" or "error" run in between starts the count again. That streak rule
    is what bounds a false dead login.

    Implements: SR-197, LLR-1730
    """
    err_text = stderr.decode("utf-8", "replace") if stderr else ""
    prompt = bool(AUTH_PROMPT.search(err_text))
    if why == "launch":
        return "error", "launch", None
    if len(stdout) > MAX_ANSWER_BYTES:
        return "error", "too-large", None
    doc = parse_answer(stdout)
    if doc is not None and doc.get("status") == "ERROR" \
            and "authenticat" in str(doc.get("error") or "").lower():
        return "auth", "auth-answer", None
    if prompt:
        return "auth", "auth-prompt", None
    if why == "timeout":
        return "error", "timeout", None
    if doc is None:
        return "error", "no-json", None
    if returncode != 0:
        return "error", "exit", None
    if doc.get("status") != "SUCCESS":
        return "error", "status", None
    data = usage_data(doc)
    if data is None:
        return "error", "shape", None
    return "ok", "ok", data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is an ANSWER (the endpoint is up); it is not followed anywhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_google_oauth(url=PROBE_URL, timeout=PROBE_TIMEOUT_SECONDS, bound=PROBE_BOUND_SECONDS):
    """Can Google's sign-in endpoint be reached right now? "answered" | "unreachable" | "failing".

    Contract:
      Inputs:  url: the endpoint (a test points it at a local server); timeout:
               per socket operation; bound: the whole probe, DNS included.
      Outputs: "failing" for an HTTP 5xx; "answered" for any other HTTP status
               (2xx, 3xx not followed, 4xx -- a bare GET normally gets 400/405);
               "unreachable" for everything else: no name, no connection, a TLS
               failure, a timeout, or the bound running out.
      Raises:  never.

    One unauthenticated GET with no body and no proxy. Nothing of the answer is
    kept or printed; only the word goes further.

    Implements: SR-197, LLR-1730
    """
    verdict = {}

    def attempt():
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
                code = response.status
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
        except Exception:
            verdict["word"] = "unreachable"
            return
        verdict["word"] = "failing" if 500 <= int(code) <= 599 else "answered"

    worker = threading.Thread(target=attempt, daemon=True)
    worker.start()
    worker.join(bound)
    return verdict.get("word", "unreachable")


def check_auth_against_google(outcome, detail_key, probe):
    """(outcome, detail key) after the probe, which runs ONLY for an "auth" run. Pure
    apart from `probe`.

    An auth answer while the endpoint agy's refresh needs is unreachable or failing
    says nothing about the login: that run is an "error". Otherwise it stays "auth".

    Implements: SR-197, LLR-1730
    """
    if outcome != "auth":
        return outcome, detail_key
    word = probe()
    if word == "unreachable":
        return "error", "auth-endpoint-unreachable"
    if word == "failing":
        return "error", "auth-endpoint-failing"
    return outcome, detail_key


def result_record(outcome, detail_key, usage, observed_at):
    """The file's one object. `observed_at` is when agy answered."""
    return {"schema": SCHEMA, "observed_at": int(observed_at), "outcome": outcome,
            "detail": DETAILS[detail_key], "usage": usage if outcome == "ok" else None}


def write_result(state_dir, record):
    """Write `record` to <state_dir>/usage.json: temp file (0600, O_EXCL, no
    symlink followed), fsync, rename. A reader sees the old file or the new one,
    never half of either."""
    final = os.path.join(state_dir, RESULT_NAME)
    tmp = os.path.join(state_dir, "." + RESULT_NAME + ".tmp")
    try:
        os.unlink(tmp)              # a leftover from a killed run, or a planted link
    except OSError:
        pass
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, final)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return final


def resolve_state_dir(environ=None):
    """$STATE_DIRECTORY (systemd exports it for StateDirectory=), else the default."""
    env = os.environ if environ is None else environ
    return (env.get("STATE_DIRECTORY") or "").strip() or DEFAULT_STATE_DIR


def collect(agy=AGY, state_dir=None, runner=None, clock=time.time, environ=None, probe=None):
    """One collection: run, classify, check an auth answer against Google, write.
    Returns (outcome, detail key, path).

    `runner` defaults to `run_agy` and `probe` to `probe_google_oauth` (both looked
    up at call time). The stamp is when agy answered, before the probe. Raises
    OSError when the result cannot be written (the caller reports it)."""
    runner = runner or run_agy
    returncode, out, err, why = runner(agy_argv(agy), HARD_TIMEOUT_SECONDS, child_env(environ))
    observed_at = clock()
    outcome, detail_key, usage = classify(returncode, out, err, why)
    # The raw output is dropped here; only the classification goes further.
    del out, err
    outcome, detail_key = check_auth_against_google(outcome, detail_key, probe or probe_google_oauth)
    path = write_result(state_dir or resolve_state_dir(environ),
                        result_record(outcome, detail_key, usage, observed_at))
    return outcome, detail_key, path


def main(argv=None):
    """Entry point: one collection, one fixed status line, the outcome's exit code."""
    try:
        outcome, detail_key, _path = collect()
    except OSError as exc:
        print("antigravity-usage: FAILED to write the result (%s)" % type(exc).__name__)
        return 2
    print("antigravity-usage: outcome=%s detail=%s" % (outcome, DETAILS[detail_key]))
    return OUTCOME_EXIT[outcome]


if __name__ == "__main__":
    sys.exit(main())
