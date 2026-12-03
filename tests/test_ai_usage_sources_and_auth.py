"""TC-1118..TC-1129 — the AI-usage feeder's second account, the Codex error
message, and the expired-login rule (plan R2 / G2, AI half). The Gemini reader
and its token keeper, tested here until 2026-12-03, were deleted with that
source (HomeHub WI-214); tests/test_gemini_source_retired.py covers the
refusal and the clean-up.

Everything here goes through the module's PUBLIC seams (`run_cycle` with injected
readers, `read_*` with `http_json` replaced, the shipped unit files and the real
`setup-ai-usage.sh` run against stubbed system commands). The assertions that
matter are made against the OTHER side of each contract:

  * the wire body NagLight receives, not the dict the reader built;
  * the state file on disk, re-read by a fresh `load_state`;
  * the panel's own provider regex, quoted from `js/views/gauges.js`.

Verifies: TC-1118..TC-1129 (SR-067, SR-068, SR-069; LLR-1047..LLR-1057)
"""

import ast
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
AI_DIR = REPO / "stack" / "ai-usage"

_spec = importlib.util.spec_from_file_location("ai_usage_feeder_sources", AI_DIR / "ai_usage_feeder.py")
feeder = importlib.util.module_from_spec(_spec)
sys.modules["ai_usage_feeder_sources"] = feeder
_spec.loader.exec_module(feeder)

# 2026-09-09 08:53 UTC: an instant at which every window in the fixtures below
# is open (the same instant tests/test_ai_usage_feeder.py derives).
NOW = 1788944000

CODEX_RESULT = json.loads("""
{"rateLimits":{"limitId":"codex","primary":{"usedPercent":34,"windowDurationMins":10080,
  "resetsAt":1789435411},"secondary":null,"planType":"prolite"}}
""")

CLAUDE_BODY = json.loads("""
{"five_hour":{"utilization":79.0,"resets_at":"2026-09-09T09:10:00.468815+00:00"},
 "seven_day":{"utilization":87.0,"resets_at":"2026-09-12T09:00:00.468835+00:00"},
 "limits":[{"kind":"weekly_scoped","group":"weekly","percent":12,"severity":"normal",
   "resets_at":"2026-09-12T09:00:00.468835+00:00",
   "scope":{"model":{"id":null,"display_name":"Fable"},"surface":null}}]}
""")

OPENCODE_BODY = json.loads("""
{"usage":{"weekly":{"status":"ok","percent":58,"resetsAt":"2026-09-14T00:00:00.458Z"},
          "monthly":{"status":"ok","percent":89,"resetsAt":"2026-09-19T00:11:19.458Z"}}}
""")

SENTINEL = "SENTINEL-TOKEN-f3a91c7e5d2b40a8"      # must never reach a message, a body or the state


def base_env(tmp_path, **extra):
    env = {
        "AI_USAGE_ENABLED": "true",
        "AI_USAGE_USER": "108000000000000000001",
        "AI_USAGE_STATE_FILE": str(tmp_path / "usage-state.json"),
        "_identity": "108000000000000000001",
        "_feed_url": "http://127.0.0.1:8787/api/feed",
        "STATE_DIRECTORY": str(tmp_path),
    }
    env.update(extra)
    return env


class Recorder(object):
    def __init__(self):
        self.bodies = []

    def __call__(self, body, url, env, timeout):
        self.bodies.append(body)
        return True, "HTTP 200"

    def by_id(self):
        return {b["id"]: b for b in self.bodies}


def cycle(env, readers, now):
    rec = Recorder()
    posted, failures = feeder.run_cycle(env, now=now, readers=readers, poster=rec)
    return rec, posted, failures


def saved_state(env):
    with open(env["AI_USAGE_STATE_FILE"], encoding="utf-8") as handle:
        return json.load(handle)


def stale_on_arrival(body):
    return "observed_at" not in body


# ═══════════════════════════════════════════════════════════════════════════
# TC-1118 — Claude account 2 (LLR-1047)
# ═══════════════════════════════════════════════════════════════════════════

# The panel derives a ring's provider from the gauge id with this regex
# (OfficeWallNaglight js/views/gauges.js, `/^ai-usage-([a-z0-9]+)(?:-|$)/`, plan
# 1 "How a ring is chosen today"). It is quoted, not imported, so a change on
# either side is a deliberate edit.
PANEL_PROVIDER_REGEX = re.compile(r"^ai-usage-([a-z0-9]+)(?:-|$)")


def test_claude2_gauges_group_under_their_own_provider_not_claude_sr067():
    providers = {}
    for spec in feeder.GAUGE_SPECS:
        match = PANEL_PROVIDER_REGEX.match(spec.key)
        assert match, spec.key
        providers.setdefault(spec.source, set()).add(match.group(1))
    # The readers' providers are all different: two accounts sharing `claude`
    # would merge into one ring on the panel. One provider per reader, except
    # Antigravity, which posts one per POOL (SR-197): its two pools never share
    # a reset, so each needs a ring of its own rather than a band inside one.
    # (Three until 2026-11-23, when Google folded Argon into the Gemini pool.)
    assert providers == {"codex": {"codex"}, "claude": {"claude"},
                         "claude2": {"claude2"},
                         "opencode": {"opencode"},
                         "antigravity": {"antigravity", "antigravity3p"}}
    owners = [p for ps in providers.values() for p in ps]
    assert len(owners) == len(set(owners)), "a provider id is claimed by two sources"


def test_account_one_keeps_exactly_the_ids_it_always_had_sr067():
    ids = [s.key for s in feeder.GAUGE_SPECS if s.source == "claude"]
    assert ids == ["ai-usage-claude-session", "ai-usage-claude-weekly",
                   "ai-usage-claude-weekly-fable"]
    assert feeder.CLAUDE_BUCKETS[0][1] == "ai-usage-claude-session"


def test_claude2_ids_and_the_fable_band_sort_after_the_weekly_headline_sr067():
    ids = [s.key for s in feeder.GAUGE_SPECS if s.source == "claude2"]
    assert ids == ["ai-usage-claude2-session", "ai-usage-claude2-weekly",
                   "ai-usage-claude2-weekly-fable"]
    assert ids == sorted(ids), "NagLight serves in id order; the Fable band must stay second"


def test_both_claude_accounts_post_independently_each_with_its_own_fable_band_sr067(tmp_path):
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude,claude2")
    readers = {
        "claude": lambda e: feeder.parse_claude(CLAUDE_BODY, e["_now"]),
        "claude2": lambda e: feeder.parse_claude(
            CLAUDE_BODY, e["_now"], feeder.CLAUDE2_BUCKETS,
            feeder.CLAUDE2_SCOPED_MODELS, "claude2"),
    }
    rec, _posted, failures = cycle(env, readers, NOW)
    assert failures == []
    assert set(rec.by_id()) == {
        "ai-usage-claude-session", "ai-usage-claude-weekly", "ai-usage-claude-weekly-fable",
        "ai-usage-claude2-session", "ai-usage-claude2-weekly", "ai-usage-claude2-weekly-fable"}
    assert rec.by_id()["ai-usage-claude2-session"]["label"] == "Claude 2 session"


def test_claude2_failure_messages_name_claude2_not_claude_sr067():
    with pytest.raises(feeder.SourceFailure) as caught:
        feeder.parse_claude({}, NOW, feeder.CLAUDE2_BUCKETS,
                            feeder.CLAUDE2_SCOPED_MODELS, "claude2")
    assert str(caught.value).startswith("claude2:")


def test_claude2_reads_its_own_credential_file_and_never_account_ones_sr067(monkeypatch, tmp_path):
    one = tmp_path / "one.json"
    two = tmp_path / "two.json"
    one.write_text('{"claudeAiOauth":{"accessToken":"TOKEN-ONE"}}', encoding="utf-8")
    two.write_text('{"claudeAiOauth":{"accessToken":"TOKEN-TWO"}}', encoding="utf-8")
    sent = []

    def fake_http_json(url, headers, timeout, data=None):
        sent.append(headers["Authorization"])
        return CLAUDE_BODY

    monkeypatch.setattr(feeder, "http_json", fake_http_json)
    env = {"AI_USAGE_CLAUDE_CREDENTIALS": str(one),
           "AI_USAGE_CLAUDE2_CREDENTIALS": str(two), "_now": NOW}
    out = feeder.read_claude2(env)
    assert sent == ["Bearer TOKEN-TWO"]
    assert set(out) == {"ai-usage-claude2-session", "ai-usage-claude2-weekly",
                        "ai-usage-claude2-weekly-fable"}
    # With only account one's knob set, claude2 must not fall back to it.
    with pytest.raises(feeder.PendingState, match="login owed.*AI_USAGE_CLAUDE2_CREDENTIALS"):
        feeder.read_claude2({"AI_USAGE_CLAUDE_CREDENTIALS": str(one), "_now": NOW})


# ═══════════════════════════════════════════════════════════════════════════
# TC-1119 — the templated refresh unit, and migrating a box that has the old one
# (LLR-1048)
# ═══════════════════════════════════════════════════════════════════════════

def test_the_untemplated_refresh_unit_is_gone_and_the_template_exists_sr067():
    assert not (AI_DIR / "homehub-claude-refresh.service").exists()
    assert not (AI_DIR / "homehub-claude-refresh.timer").exists()
    assert (AI_DIR / "homehub-claude-refresh@.service").exists()
    assert (AI_DIR / "homehub-claude-refresh@.timer").exists()


def test_the_template_carries_no_per_account_path_so_an_instance_cannot_inherit_one_sr067():
    """Every path an instance may write comes from ITS drop-in. A ReadWritePaths=
    in the template would be inherited by account 2's instance too -- a grant of
    account 1's files to the unit that must not touch them."""
    text = (AI_DIR / "homehub-claude-refresh@.service").read_text(encoding="utf-8")
    directives = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    assert not [l for l in directives if l.startswith("ReadWritePaths=")]
    assert not [l for l in directives if l.startswith(("User=", "Group="))]
    assert not [l for l in directives if "CLAUDE_CONFIG_DIR" in l]
    assert [l for l in directives if l.startswith("Description=") and "%i" in l]


def _bash_can_see(path):
    bash = shutil.which("bash")
    if not bash:
        return None
    probe = subprocess.run([bash, "-c", 'test -d "$1" && echo yes', "_", path.as_posix()],
                           capture_output=True, text=True)
    return bash if probe.stdout.strip() == "yes" else None


STUBS = {
    "id": '#!/usr/bin/env bash\nexit 0\n',
    "getent": '#!/usr/bin/env bash\necho "homehub-ai:x:1001:1001::/home/homehub-ai:/bin/bash"\n',
    # `is-active` answers "activating" for the first STUB_ACTIVE_CALLS calls (a
    # refresher run still in progress) and "inactive" after, like the real one
    # (which also exits non-zero for anything but "active").
    # Models which timers are enabled-and-active ($SANDBOX/enabled): the migration
    # reads the REAL state of both timers before it changes anything.
    "systemctl": """#!/usr/bin/env bash
echo "$*" >> "$SANDBOX/systemctl.log"
touch "$SANDBOX/enabled"
unit="${@: -1}"
case "$1" in
  is-active|is-enabled)
    case "$2" in
      *.service)
        if [ "$1" = "is-active" ]; then
          n=$(cat "$SANDBOX/active.count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$SANDBOX/active.count"
          if [ "$n" -le "${STUB_ACTIVE_CALLS:-0}" ]; then echo activating; exit 3; fi
          echo inactive; exit 3
        fi
        echo disabled; exit 1 ;;
      *)
        if grep -qx -- "$2" "$SANDBOX/enabled"; then
          [ "$1" = "is-active" ] && echo active || echo enabled; exit 0
        fi
        [ "$1" = "is-active" ] && { echo inactive; exit 3; } || { echo disabled; exit 1; } ;;
    esac ;;
  enable) grep -qx -- "$unit" "$SANDBOX/enabled" || echo "$unit" >> "$SANDBOX/enabled" ;;
  disable) grep -vx -- "$unit" "$SANDBOX/enabled" > "$SANDBOX/enabled.tmp"; mv "$SANDBOX/enabled.tmp" "$SANDBOX/enabled" ;;
esac
exit 0
""",
    # Only paths under the sandbox are made; everything else (/var/lib/..., the
    # account's real home) is a no-op so the test can run unprivileged anywhere.
    "install": """#!/usr/bin/env bash
dirmode=0; args=()
while [ $# -gt 0 ]; do
  case "$1" in
    -d) dirmode=1 ;;
    -m|-o|-g) shift ;;
    -*) ;;
    *) args+=("$1") ;;
  esac
  shift
done
if [ "$dirmode" = 1 ]; then
  for d in "${args[@]}"; do case "$d" in "$SANDBOX"*) mkdir -p "$d" ;; esac; done
else
  cp "${args[0]}" "${args[1]}"
fi
""",
}


def run_setup(tmp_path, sources, legacy=False, extra_env=None):
    """Run the REAL setup-ai-usage.sh with stubbed id/getent/install/systemctl."""
    bash = _bash_can_see(tmp_path)
    if not bash:
        pytest.skip("no POSIX bash that can see the test sandbox")
    sandbox = tmp_path / "sandbox"
    stubs = tmp_path / "stubs"
    units = sandbox / "units"
    stubs.mkdir(parents=True, exist_ok=True)
    units.mkdir(parents=True, exist_ok=True)
    for name, body in STUBS.items():
        path = stubs / name
        with open(str(path), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
        path.chmod(0o755)
    if legacy:
        (units / "homehub-claude-refresh.service").write_text("[Service]\n# OLD\n", encoding="utf-8")
        (units / "homehub-claude-refresh.timer").write_text("[Timer]\n# OLD\n", encoding="utf-8")
        (units / "homehub-claude-refresh.service.d").mkdir()
        (units / "homehub-claude-refresh.service.d" / "10-account.conf").write_text(
            "[Service]\nUser=homehub-ai\n", encoding="utf-8")
    env_file = tmp_path / "stack.env"
    env_file.write_text(
        "AI_USAGE_ENABLED=true\nAI_USAGE_USER=108000000000000000001\n"
        "AI_USAGE_FEED_URL=http://127.0.0.1:8787/api/feed\nAI_USAGE_SOURCES=%s\n" % sources,
        encoding="utf-8")
    env = dict(os.environ)
    env.update({"PATH": str(stubs) + os.pathsep + env["PATH"],
                "SANDBOX": sandbox.as_posix(),
                "AI_USAGE_ENV_FILE": env_file.as_posix(),
                "AI_USAGE_UNIT_DIR": units.as_posix()})
    for key in ("AI_USAGE_SOURCES", "AI_USAGE_USER_ACCOUNT"):
        env.pop(key, None)
    env.update(extra_env or {})
    counter = sandbox / "active.count"
    if counter.exists():
        counter.unlink()
    done = subprocess.run([bash, (AI_DIR / "setup-ai-usage.sh").as_posix()],
                          env=env, capture_output=True, text=True)
    log = sandbox / "systemctl.log"
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return done, units, calls


def test_setup_installs_account_one_exactly_as_the_old_unit_did_sr067(tmp_path):
    done, units, calls = run_setup(tmp_path, "codex,claude,opencode")
    assert done.returncode == 0, done.stdout + done.stderr
    dropin = (units / "homehub-claude-refresh@claude.service.d" / "10-account.conf").read_text(encoding="utf-8")
    assert "User=homehub-ai" in dropin and "Group=homehub-ai" in dropin
    # THE SAME TWO PATHS the un-templated unit granted, from the account's real home.
    assert "ReadWritePaths=-/home/homehub-ai/.claude -/home/homehub-ai/.claude.json" in dropin
    assert "CLAUDE_CONFIG_DIR" not in dropin, "account 1 uses the CLI's default config"
    assert "enable --now homehub-claude-refresh@claude.timer" in calls
    # Nothing opt-in leaks onto a box that did not ask for it.
    assert not (units / "homehub-claude-refresh@claude2.service.d").exists()
    assert not [c for c in calls if c.startswith("enable") and "claude2" in c]


def test_setup_migrates_the_old_unit_and_never_has_both_timers_enabled_sr067(tmp_path):
    done, units, calls = run_setup(tmp_path, "codex,claude,opencode", legacy=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (units / "homehub-claude-refresh.service").exists()
    assert not (units / "homehub-claude-refresh.timer").exists()
    assert not (units / "homehub-claude-refresh.service.d").exists()
    assert "Migrated" in done.stdout
    old_off = calls.index("disable --now homehub-claude-refresh.timer")
    new_on = calls.index("enable --now homehub-claude-refresh@claude.timer")
    assert old_off < new_on, "the old timer must be stopped BEFORE the new one starts"
    assert "daemon-reload" in calls[old_off:new_on]


def test_migration_waits_for_a_running_refresh_instead_of_killing_it_sr067(tmp_path):
    """A `claude -p /usage` killed mid-rotation can lose the single-use refresh
    token. The old timer is disabled (no new run), the running one is WAITED for,
    the service is never `stop`ped, and only then are the files removed."""
    done, units, calls = run_setup(
        tmp_path, "codex,claude,opencode", legacy=True,
        extra_env={"STUB_ACTIVE_CALLS": "3", "AI_USAGE_MIGRATION_POLL_SECONDS": "0.05",
                   "AI_USAGE_MIGRATION_WAIT_SECONDS": "30"})
    assert done.returncode == 0, done.stdout + done.stderr
    polls = [i for i, c in enumerate(calls) if c == "is-active homehub-claude-refresh.service"]
    assert len(polls) == 4, "three 'activating' answers, then 'inactive'"
    timer_off = calls.index("disable --now homehub-claude-refresh.timer")
    assert timer_off < polls[0]
    # (an early daemon-reload now precedes the wait, so the one that matters is
    # the one AFTER the last poll)
    assert polls[-1] < calls.index("daemon-reload", polls[-1]) < calls.index(
        "enable --now homehub-claude-refresh@claude.timer")
    assert not [c for c in calls if c.startswith("stop ") and "claude-refresh" in c], \
        "the running service must never be stopped"
    assert "WARNING" not in done.stdout
    assert not (units / "homehub-claude-refresh.service").exists()


def test_migration_defers_when_the_old_refresher_is_still_busy_and_never_races_it_sr067(tmp_path):
    """Two refreshers rotating account 1's single-use token lose the live login, so
    a legacy service still running at the deadline DEFERS the migration: the old
    unit stays, the new @claude timer is NOT enabled, nothing is stopped, and the
    script exits 3 (everything else converged) for the runbook to act on."""
    done, units, calls = run_setup(
        tmp_path, "codex,claude,opencode", legacy=True,
        extra_env={"STUB_ACTIVE_CALLS": "100000", "AI_USAGE_MIGRATION_POLL_SECONDS": "0.2",
                   "AI_USAGE_MIGRATION_WAIT_SECONDS": "1"})
    assert done.returncode == 3, done.stdout + done.stderr
    assert "WARNING: homehub-claude-refresh.service was still activating" in done.stdout
    assert "DEFERRED" in done.stdout
    assert not [c for c in calls if c.startswith("stop ") and "claude-refresh" in c]
    assert (units / "homehub-claude-refresh.service").exists()
    assert (units / "homehub-claude-refresh.timer").exists()
    assert "enable --now homehub-claude-refresh@claude.timer" not in calls
    assert "enable --now homehub-ai-usage.timer" in calls


def test_setup_is_idempotent_on_a_migrated_box_sr067(tmp_path):
    first, units, _ = run_setup(tmp_path, "codex,claude,opencode", legacy=True)
    before = {p.relative_to(units).as_posix(): p.read_text(encoding="utf-8")
              for p in units.rglob("*") if p.is_file()}
    second, units2, calls = run_setup(tmp_path, "codex,claude,opencode")
    assert first.returncode == second.returncode == 0
    after = {p.relative_to(units2).as_posix(): p.read_text(encoding="utf-8")
             for p in units2.rglob("*") if p.is_file()}
    assert before == after
    assert "Migrated" not in second.stdout


def test_setup_gives_account_two_only_its_own_directory_sr067(tmp_path):
    # The shipped credential defaults, so every login is OWED (the status step
    # prints a sign-in recipe only for a login that is actually owed).
    knobs = {"AI_USAGE_CLAUDE_CREDENTIALS": "/home/homehub-ai/.claude/.credentials.json",
             "AI_USAGE_CLAUDE2_CREDENTIALS": "/home/homehub-ai/.claude-2/.credentials.json",
             "AI_USAGE_OPENCODE_AUTH": "/home/homehub-ai/.local/share/opencode/auth.json"}
    done, units, calls = run_setup(tmp_path, "claude,claude2,codex,opencode",
                                   extra_env=dict(knobs, AI_USAGE_USER_ACCOUNT="homehub-ai",
                                                  # Git Bash would rewrite these POSIX paths for the status step's python
                                                  MSYS2_ENV_CONV_EXCL=";".join(knobs),
                                                  # no runuser here: act as the caller, so the logins are checkable
                                                  AI_CLI_RUNAS="env"))
    assert done.returncode == 0, done.stdout + done.stderr
    two = (units / "homehub-claude-refresh@claude2.service.d" / "10-account.conf").read_text(encoding="utf-8")
    assert "Environment=CLAUDE_CONFIG_DIR=/home/homehub-ai/.claude-2" in two
    rw = [l for l in two.splitlines() if l.startswith("ReadWritePaths=")]
    assert rw == ["ReadWritePaths=-/home/homehub-ai/.claude-2"], rw
    # Whatever the hub's CLI build does with .claude.json, account 2's instance is
    # NEVER granted account 1's copy (the placement was measured on Windows only).
    assert "/.claude.json" not in two
    one = (units / "homehub-claude-refresh@claude.service.d" / "10-account.conf").read_text(encoding="utf-8")
    assert ".claude-2" not in one, "account 1's instance must not be able to write account 2's"
    assert "enable --now homehub-claude-refresh@claude2.timer" in calls
    # The operator is told the right sign-in command for every source.
    assert "claude auth login" in done.stdout
    assert "CLAUDE_CONFIG_DIR=/home/homehub-ai/.claude-2" in done.stdout


def test_dropping_a_source_removes_its_keeper_sr067(tmp_path):
    run_setup(tmp_path, "claude,claude2,codex,opencode")
    done, units, calls = run_setup(tmp_path, "claude,codex,opencode")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (units / "homehub-claude-refresh@claude2.service.d").exists()
    assert "disable --now homehub-claude-refresh@claude2.timer" in calls


def test_setup_no_longer_tells_the_operator_to_run_setup_token_sr067():
    """`claude setup-token` mints an automation token WITHOUT the user:profile
    scope the usage endpoint needs (open-items C70): the gauge stays unavailable
    behind a login that looks fine. The right command is `claude auth login`."""
    setup = (AI_DIR / "setup-ai-usage.sh").read_text(encoding="utf-8")
    assert "claude auth login" in setup
    suggested = [l for l in setup.splitlines()
                 if "claude setup-token" in l and "NOT" not in l and not l.lstrip().startswith("#")
                 and "say" in l and "THE COMMAND IS" not in l]
    commands = [l for l in setup.splitlines() if "&& claude setup-token" in l]
    assert not commands, "setup must not RUN-suggest setup-token: %r" % commands
    assert not [l for l in suggested if "sh -c" in l]


def test_setup_script_parses_sr067():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    done = subprocess.run([bash, "-n", (AI_DIR / "setup-ai-usage.sh").as_posix()],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# ═══════════════════════════════════════════════════════════════════════════
# http_json's POST path (kept: the Gemini reader that used it is deleted)
# ═══════════════════════════════════════════════════════════════════════════

class _LoopbackOpener(object):
    """vendor_opener replaced by one that sends the request to a LOCAL server."""

    def __init__(self, base, status=200, body=b"{}"):
        self.base, self.status, self.body = base, status, body

    def open(self, request, timeout=None):
        import urllib.request
        rewritten = urllib.request.Request(
            self.base + "/x", data=request.data, headers=dict(request.header_items()),
            method=request.get_method())
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(rewritten, timeout=5)


def test_http_json_posts_json_with_the_bearer_and_refuses_http_sr067(monkeypatch):
    from conftest import loopback_server

    def answer(handler):
        payload = b'{"ok": true}'
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    with loopback_server(answer) as (base, seen):
        monkeypatch.setattr(feeder, "vendor_opener", lambda: _LoopbackOpener(base))
        out = feeder.http_json("https://vendor.example.invalid/v1:quota",
                               {"Authorization": "Bearer T"}, 5, data={"project": "p"})
    assert out == {"ok": True}
    request = seen[0]
    assert json.loads(request["body"]) == {"project": "p"}
    assert request["headers"]["Content-Type"] == "application/json"
    assert request["headers"]["Authorization"] == "Bearer T"
    with pytest.raises(feeder.SourceFailure, match="must be https"):
        feeder.http_json("http://vendor.example.invalid/x", {}, 5, data={})


# ═══════════════════════════════════════════════════════════════════════════
# TC-1123 — the Codex reader says why it failed (LLR-1052)
# ═══════════════════════════════════════════════════════════════════════════

class FakeStdin(object):
    def write(self, _text):
        return 0

    def flush(self):
        pass


class FakeChild(object):
    def __init__(self, frames):
        self.stdin = FakeStdin()
        self.stdout = io.StringIO("".join(json.dumps(f) + "\n" for f in frames))

    def kill(self):
        pass


def run_codex_with(monkeypatch, frames):
    monkeypatch.setattr(feeder.subprocess, "Popen", lambda *a, **k: FakeChild(frames))
    real_sleep = feeder.time.sleep
    monkeypatch.setattr(feeder.time, "sleep", lambda s: real_sleep(0.001))
    return feeder.read_codex({"AI_USAGE_TIMEOUT_SECONDS": "5", "_now": NOW})


TOKEN_EXPIRED_FRAME = {"jsonrpc": "2.0", "id": 2, "error": {
    "code": -32603,
    "message": ("failed to fetch rate limits: 401 Unauthorized; body={\"error\":{"
                "\"code\":\"token_expired\",\"message\":\"Provided authentication token "
                "is expired. Please try signing in again.\"}}")}}


def test_a_token_expired_error_frame_shows_its_message_sr069(monkeypatch):
    with pytest.raises(feeder.SourceFailure) as caught:
        run_codex_with(monkeypatch, [TOKEN_EXPIRED_FRAME])
    text = str(caught.value)
    assert text.startswith("codex: JSON-RPC error -32603: ")
    assert "token_expired" in text, "this word was invisible for six days"
    assert "Please try signing in again" in text


def test_a_token_expired_frame_is_an_authentication_failure_sr068(monkeypatch):
    with pytest.raises(feeder.AuthFailure) as caught:
        run_codex_with(monkeypatch, [TOKEN_EXPIRED_FRAME])
    assert caught.value.code == "token_expired"


@pytest.mark.parametrize("message", [
    "internal error: the sandbox could not start",
    "failed to read 401 bytes from the rollout file",           # a bare 401 is not a login
    "rate limit endpoint returned HTTP 500",
])
def test_other_codex_errors_are_plain_failures_sr068(monkeypatch, message):
    frame = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": message}}
    with pytest.raises(feeder.SourceFailure) as caught:
        run_codex_with(monkeypatch, [frame])
    assert not isinstance(caught.value, feeder.AuthFailure)
    assert message in str(caught.value)


@pytest.mark.parametrize("secret", [
    "Bearer " + SENTINEL,
    "eyJhbGciOiJSUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + SENTINEL,
    "sk-proj-" + SENTINEL,
    "ya29." + SENTINEL,
    SENTINEL * 2,
    "1//0g" + SENTINEL,
])
def test_a_token_shaped_string_in_the_message_is_redacted_sr069(monkeypatch, secret):
    frame = {"jsonrpc": "2.0", "id": 2, "error": {
        "code": -32603, "message": "token_expired for request with header %s end" % secret}}
    with pytest.raises(feeder.AuthFailure) as caught:
        run_codex_with(monkeypatch, [frame])
    text = str(caught.value)
    assert SENTINEL not in text, text
    assert "token_expired" in text


def test_redaction_happens_before_truncation_sr069():
    """Cutting first could leave a prefix of a token that no pattern recognises."""
    text = "x" * 150 + " Bearer " + SENTINEL + SENTINEL
    out = feeder.redact_remote_text(text)
    assert SENTINEL[:12] not in out
    assert len(out) <= 200


def test_the_error_message_is_truncated_and_cannot_forge_a_journal_line_sr069(monkeypatch):
    frame = {"jsonrpc": "2.0", "id": 2, "error": {
        "code": -32603, "message": ("a b " * 200) + "\nai-usage: gemini UNAVAILABLE\r\n"}}
    with pytest.raises(feeder.SourceFailure) as caught:
        run_codex_with(monkeypatch, [frame])
    text = str(caught.value)
    assert "\n" not in text and "\r" not in text
    assert len(text) < 260


def test_a_malformed_error_object_still_fails_closed_sr069(monkeypatch):
    for error in (None, "boom", 7, {}):
        with pytest.raises(feeder.SourceFailure):
            run_codex_with(monkeypatch, [{"jsonrpc": "2.0", "id": 2, "error": error}])


# ═══════════════════════════════════════════════════════════════════════════
# TC-1124 — what counts as authentication, and what must not (LLR-1053)
# ═══════════════════════════════════════════════════════════════════════════

class _Opener(object):
    def __init__(self, code):
        self.code = code

    def open(self, request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, self.code, "x", {}, io.BytesIO(b"SENTINEL body"))


@pytest.mark.parametrize("code,auth", [(401, True), (403, False), (404, False),
                                       (429, False), (500, False), (503, False)])
def test_only_an_http_401_is_authentication_sr068(monkeypatch, code, auth):
    monkeypatch.setattr(feeder, "vendor_opener", lambda: _Opener(code))
    with pytest.raises(feeder.SourceFailure) as caught:
        feeder.http_json("https://example.invalid/x", {}, 5)
    assert isinstance(caught.value, feeder.AuthFailure) is auth
    if auth:
        assert caught.value.status == 401
    assert "SENTINEL" not in str(caught.value), "a response body never reaches the message"


def test_auth_failure_is_a_source_failure_so_old_handlers_still_work_sr068():
    assert issubclass(feeder.AuthFailure, feeder.SourceFailure)


def test_claude_no_usable_key_is_authentication_for_claude_only_sr068(monkeypatch, tmp_path):
    creds = tmp_path / ".credentials.json"
    creds.write_text('{"claudeAiOauth":{"scopes":["user:profile"]}}', encoding="utf-8")    # no accessToken
    auth = tmp_path / "auth.json"
    auth.write_text('{"someprovider":{"type":"api","key":"K"}}', encoding="utf-8")        # renamed schema
    monkeypatch.setattr(feeder, "http_json", lambda *a, **k: pytest.fail("no network call expected"))

    with pytest.raises(feeder.AuthFailure) as caught:
        feeder.read_claude({"AI_USAGE_CLAUDE_CREDENTIALS": str(creds), "_now": NOW})
    assert caught.value.code == "no_usable_key"
    with pytest.raises(feeder.AuthFailure):
        feeder.read_claude2({"AI_USAGE_CLAUDE2_CREDENTIALS": str(creds), "_now": NOW})

    # The SAME words from the OpenCode reader are NOT authentication: a renamed
    # schema once produced them from a perfectly good credential.
    with pytest.raises(feeder.SourceFailure) as other:
        feeder.read_opencode({"AI_USAGE_OPENCODE_AUTH": str(auth), "_now": NOW})
    assert "carries no usable key" in str(other.value)
    assert not isinstance(other.value, feeder.AuthFailure)


def test_an_unreadable_credential_file_is_not_authentication_sr068(tmp_path):
    with pytest.raises(feeder.SourceFailure) as caught:
        feeder.read_claude({"AI_USAGE_CLAUDE_CREDENTIALS": str(tmp_path / "missing.json"), "_now": NOW})
    assert not isinstance(caught.value, feeder.AuthFailure)


def test_no_reader_rewraps_an_authfailure_as_a_plain_failure_sr068():
    """The class must REACH run_cycle. A handler like `except SourceFailure as e:
    raise SourceFailure(...)` in any reader would turn a dead login back into a
    network blip. Checked structurally, per reader."""
    tree = ast.parse((AI_DIR / "ai_usage_feeder.py").read_text(encoding="utf-8"))
    readers = {"read_codex", "_read_claude_account", "read_claude", "read_claude2",
               "read_opencode", "http_json"}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in readers:
            for handler in [n for n in ast.walk(node) if isinstance(n, ast.ExceptHandler)]:
                names = ast.dump(handler.type) if handler.type is not None else ""
                catches_plain = "SourceFailure" in names and "AuthFailure" not in names
                reraises_plain = any(
                    isinstance(r, ast.Raise) and r.exc is not None
                    and isinstance(r.exc, ast.Call)
                    and getattr(r.exc.func, "id", "") == "SourceFailure"
                    for r in ast.walk(handler))
                assert not (catches_plain and reraises_plain), \
                    "%s re-wraps a SourceFailure (and so an AuthFailure)" % node.name


def test_run_cycle_catches_authfailure_before_sourcefailure_sr068():
    tree = ast.parse((AI_DIR / "ai_usage_feeder.py").read_text(encoding="utf-8"))
    run = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_cycle"][0]
    handlers = [h for h in ast.walk(run) if isinstance(h, ast.ExceptHandler) and h.type is not None]
    order = [ast.dump(h.type) for h in handlers]
    first_auth = next(i for i, d in enumerate(order) if "AuthFailure" in d)
    first_plain = next(i for i, d in enumerate(order) if "SourceFailure" in d and "AuthFailure" not in d)
    assert first_auth < first_plain


# ═══════════════════════════════════════════════════════════════════════════
# TC-1125 — the authentication history lives in the state file (LLR-1054).
# REVISED 2026-10-22 (W11): "two consecutive cycles" became "at least two failed
# ATTEMPTS spanning at least AUTH_CONFIRM_SECONDS", because the timer now runs
# every minute. Every test that pinned the old rule is rewritten here.
# ═══════════════════════════════════════════════════════════════════════════

def auth_dead(e):
    raise feeder.AuthFailure("codex: HTTP 401", status=401)


def blip(e):
    raise feeder.SourceFailure("codex: URLError")


def good_codex(e):
    return feeder.parse_codex(CODEX_RESULT, e["_now"])


def codex_env(tmp_path, **extra):
    """Codex read every minute, so a test can step one cycle per 60 s. Its
    shipped default is 120 s (SR-095); the cadence tests cover that."""
    extra.setdefault("AI_USAGE_SOURCES", "codex")
    extra.setdefault("AI_USAGE_CODEX_INTERVAL", "60")
    return base_env(tmp_path, **extra)


def schedule_of(env, source):
    return saved_state(env)[feeder.SCHEDULE_KEY][source]


def fail_until_confirmed(env, readers, start):
    """Failed attempts every 60 s from `start` until the span reaches the
    confirmation threshold. Returns (rec, failures, time of the last attempt)."""
    t = start
    while True:
        rec, _p, failures = cycle(env, readers, t)
        if t - start >= feeder.AUTH_CONFIRM_SECONDS:
            return rec, failures, t
        t += 60


def test_one_auth_failure_still_reposts_the_last_reading_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    rec, _p, failures = cycle(env, {"codex": auth_dead}, NOW + 60)
    assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(NOW), "not confirmed yet"
    assert rec.bodies[0]["value"] == 66.0
    entry = schedule_of(env, "codex")
    assert (entry["auth_since"], entry["auth_attempts"]) == (NOW + 60, 1)
    assert any("authentication failure, attempt 1 over 0s - last reading kept" in line
               for line in failures)


def test_attempts_inside_ten_minutes_never_grey_however_many_there_are_sr068(tmp_path):
    """The rule the minute timer forced: two failed reads two minutes apart are
    a blip, not a dead login (the old two-cycle rule would grey here)."""
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    for step in range(60, feeder.AUTH_CONFIRM_SECONDS + 1, 60):      # ten attempts, 540 s
        rec, _p, failures = cycle(env, {"codex": auth_dead}, NOW + step)
        assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(NOW), step
    assert schedule_of(env, "codex")["auth_attempts"] == 10
    assert not any("CONFIRMED" in line for line in failures)


def test_failed_attempts_spanning_ten_minutes_post_no_observed_at_and_mark_the_entry_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    rec, failures, last = fail_until_confirmed(env, {"codex": auth_dead}, NOW + 60)
    assert last - (NOW + 60) == feeder.AUTH_CONFIRM_SECONDS
    assert stale_on_arrival(rec.bodies[0]) and not feeder.is_fresh(rec.bodies[0], last)
    state = saved_state(env)
    assert state["ai-usage-codex"] == {"auth_failed": True, "at": last}, \
        "marked, and the KEY is kept"
    assert any("CONFIRMED" in line for line in failures)


def test_two_attempts_ten_minutes_apart_are_enough_sr068(tmp_path):
    """At least two attempts AND at least the span: a source read every 10 min
    confirms on its second failed read, exactly as the old 10-minute timer did."""
    env = codex_env(tmp_path, AI_USAGE_CODEX_INTERVAL="600")
    cycle(env, {"codex": good_codex}, NOW)
    rec, _p, _f = cycle(env, {"codex": auth_dead}, NOW + 600)
    assert not stale_on_arrival(rec.bodies[0])
    rec, _p, failures = cycle(env, {"codex": auth_dead}, NOW + 1200)
    assert stale_on_arrival(rec.bodies[0])
    assert any("attempt 2 over 600s - CONFIRMED" in line for line in failures)


def test_the_history_survives_a_restart_sr068(tmp_path):
    """Save, load_state in a fresh process-equivalent, keep counting, confirm."""
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    cycle(env, {"codex": auth_dead}, NOW + 60)
    reloaded = feeder.load_state(env["AI_USAGE_STATE_FILE"], NOW + 90)
    assert reloaded[feeder.SCHEDULE_KEY]["codex"]["auth_attempts"] == 1
    rec, _f, last = fail_until_confirmed(env, {"codex": auth_dead}, NOW + 120)
    assert stale_on_arrival(rec.bodies[0])
    assert feeder.load_state(env["AI_USAGE_STATE_FILE"], last + 30)[
        feeder.SCHEDULE_KEY]["codex"]["auth_since"] == NOW + 60, "the run began at the FIRST failure"


def test_a_success_resets_the_history_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    for step in range(60, 600, 60):
        cycle(env, {"codex": auth_dead}, NOW + step)
    cycle(env, {"codex": good_codex}, NOW + 600)
    assert "auth_since" not in schedule_of(env, "codex")
    rec, _p, _f = cycle(env, {"codex": auth_dead}, NOW + 660)
    assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(NOW + 600), \
        "auth, success, auth starts a NEW run: one attempt, not ten"
    assert schedule_of(env, "codex")["auth_attempts"] == 1


def test_a_non_auth_failure_between_auth_failures_neither_resets_nor_counts_sr068(tmp_path):
    """REVISED (W11). A network blip says nothing about the login, so it is
    evidence neither way: the run keeps its start and its count. (The old
    two-cycle rule reset here, which let a flaky link hold a dead login green.)"""
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    cycle(env, {"codex": auth_dead}, NOW + 60)
    cycle(env, {"codex": blip}, NOW + 120)
    entry = schedule_of(env, "codex")
    assert (entry["auth_since"], entry["auth_attempts"]) == (NOW + 60, 1)
    rec, _p, failures = cycle(env, {"codex": auth_dead}, NOW + 60 + feeder.AUTH_CONFIRM_SECONDS)
    assert stale_on_arrival(rec.bodies[0]), "attempts at +60 and +660: confirmed"
    assert schedule_of(env, "codex")["auth_attempts"] == 2


def test_the_history_is_per_source_not_global_sr068(tmp_path):
    env = codex_env(tmp_path, AI_USAGE_SOURCES="codex,opencode")
    ok_open = {"opencode": lambda e: feeder.parse_opencode(OPENCODE_BODY, e["_now"])}
    cycle(env, {"codex": good_codex, **ok_open}, NOW)
    rec, _f, _last = fail_until_confirmed(env, {"codex": auth_dead, **ok_open}, NOW + 60)
    by_id = rec.by_id()
    assert stale_on_arrival(by_id["ai-usage-codex"])
    assert not stale_on_arrival(by_id["ai-usage-opencode-weekly"]), "opencode is healthy"
    assert "auth_since" not in schedule_of(env, "opencode")


def test_a_source_that_is_switched_off_forgets_its_history_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    cycle(env, {"codex": auth_dead}, NOW + 60)
    off = codex_env(tmp_path, AI_USAGE_SOURCES="opencode")
    cycle(off, {"opencode": lambda e: feeder.parse_opencode(OPENCODE_BODY, e["_now"])}, NOW + 120)
    assert "codex" not in saved_state(off)[feeder.SCHEDULE_KEY]


GOOD_ENTRY = {"last_attempt": NOW, "next_due": NOW + 60, "hold": False, "backoff": 0,
              "last_outcome": "ok"}


@pytest.mark.parametrize("change,kept", [
    ({}, True),
    ({"auth_since": NOW - 600, "auth_last": NOW, "auth_attempts": 3, "last_outcome": "auth"}, True),
    ({"auth_since": NOW - 600, "auth_last": NOW - 600, "auth_attempts": 1}, True),
    ({"auth_since": NOW - 60, "auth_last": NOW - 600, "auth_attempts": 2}, False),   # last before first
    ({"auth_since": NOW - 60, "auth_last": NOW + 60, "auth_attempts": 2}, False),    # after the attempt
    ({"auth_since": NOW - 60, "auth_attempts": 2}, False),                           # no auth_last
    ({"ratelimit": {"retry-after": "120"}}, True),
    ({"last_attempt": True}, False), ({"last_attempt": "x"}, False),
    ({"last_attempt": 5}, False),                                   # before the epoch floor
    ({"last_attempt": NOW + 3600, "next_due": NOW + 3660}, False),   # the clock went back
    ({"next_due": NOW - 1}, False),                                  # due before it was tried
    ({"next_due": NOW + 2 * 86400}, False),                          # past the Retry-After bound
    ({"hold": 1}, False), ({"backoff": -1}, False), ({"backoff": 31}, False),
    ({"backoff": True}, False), ({"last_outcome": "skipped"}, False),
    ({"auth_since": NOW + 1, "auth_last": NOW + 1, "auth_attempts": 1}, False),  # after the last attempt
    ({"auth_since": NOW - 60}, False),                               # half an auth run
    ({"auth_since": NOW - 60, "auth_last": NOW, "auth_attempts": 0}, False),
    ({"ratelimit": {"set-cookie": "a=b"}}, False),                   # not a rate-limit header
    ({"ratelimit": {"retry-after": "x" * 65}}, False),
    ({"ratelimit": "120"}, False),
])
def test_the_schedule_has_its_own_validator_sr068(change, kept):
    entry = dict(GOOD_ENTRY, **change)
    got = feeder.validate_schedule({"codex": entry, "not-a-source": GOOD_ENTRY}, feeder.SOURCE_READERS, NOW)
    assert ("codex" in got) is kept
    assert "not-a-source" not in got


@pytest.mark.parametrize("entry", [[], "x", None, 7])
def test_a_schedule_that_is_not_an_object_is_empty_sr068(entry):
    assert feeder.validate_schedule(entry, feeder.SOURCE_READERS, NOW) == {}


@pytest.mark.parametrize("entry,ok", [
    ({"auth_failed": True, "at": NOW}, True),
    ({"auth_failed": True, "at": float(NOW)}, True),
    ({"auth_failed": False, "at": NOW}, False),
    ({"auth_failed": 1, "at": NOW}, False),
    ({"auth_failed": True}, False),
    ({"auth_failed": True, "at": "now"}, False),
    ({"auth_failed": True, "at": True}, False),
    ({"auth_failed": True, "at": 5}, False),                       # before the epoch floor
    ({"auth_failed": True, "at": NOW + 10 * 3600}, False),         # from the future
    ({"auth_failed": True, "at": float("nan")}, False),
    ("auth_failed", False), (None, False), ([], False),
])
def test_the_marker_has_its_own_validator_sr068(entry, ok):
    got = feeder.validate_auth_marker(entry, NOW)
    assert (got is not None) is ok


def test_load_state_keeps_the_schedule_and_markers_and_drops_junk_sr068(tmp_path):
    path = tmp_path / "usage-state.json"
    path.write_text(json.dumps({
        feeder.SCHEDULE_KEY: {"codex": GOOD_ENTRY, "bogus": GOOD_ENTRY,
                              "claude": dict(GOOD_ENTRY, backoff="x")},
        "ai-usage-codex": {"auth_failed": True, "at": NOW},
        "ai-usage-claude-session": {"value": 12.0, "observed_at": NOW, "window_end": NOW + 3600,
                                    "window_seconds": 18000},
        "ai-usage-claude-weekly": {"auth_failed": "yes", "at": NOW},
        "junk": 5}), encoding="utf-8")
    state = feeder.load_state(str(path), NOW + 5)
    assert state[feeder.SCHEDULE_KEY] == {"codex": GOOD_ENTRY}
    assert state["ai-usage-codex"] == {"auth_failed": True, "at": NOW}
    assert "ai-usage-claude-session" in state
    assert "ai-usage-claude-weekly" not in state and "junk" not in state


def test_a_state_file_from_before_w11_loads_and_its_old_counter_is_dropped_sr068(tmp_path):
    """The deployed hub's state file carries `__auth_failures__`. The upgrade
    must keep every reading and marker, drop the counter, and post as usual."""
    env = codex_env(tmp_path)
    (tmp_path / "usage-state.json").write_text(json.dumps({
        "__auth_failures__": {"codex": 1},
        "ai-usage-codex": {"value": 34.0, "observed_at": NOW - 60, "window_end": 1789435411,
                           "window_seconds": 7 * 24 * 3600}}), encoding="utf-8")
    rec, _p, failures = cycle(env, {"codex": blip}, NOW)
    assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(NOW - 60), "the reading survived"
    state = saved_state(env)
    assert "__auth_failures__" not in state
    assert "auth_since" not in state[feeder.SCHEDULE_KEY]["codex"], "history restarts"


def test_the_state_file_holds_numbers_and_flags_only_sr068(tmp_path):
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")
    creds = tmp_path / ".credentials.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": SENTINEL}}), encoding="utf-8")
    env["AI_USAGE_CLAUDE_CREDENTIALS"] = str(creds)
    readers = {"claude": feeder.read_claude}
    import unittest.mock as mock
    with mock.patch.object(feeder, "http_json",
                           side_effect=feeder.AuthFailure("claude: HTTP 401", status=401)):
        cycle(env, readers, NOW)
        cycle(env, readers, NOW + 60)
    text = (tmp_path / "usage-state.json").read_text(encoding="utf-8")
    assert SENTINEL not in text and "Bearer" not in text
    assert json.loads(text)[feeder.SCHEDULE_KEY]["claude"]["auth_attempts"] == 2


# ═══════════════════════════════════════════════════════════════════════════
# TC-1126 — marked, sticky, and the optional gauge still posts (LLR-1055)
# ═══════════════════════════════════════════════════════════════════════════

def claude_ok(e):
    return feeder.parse_claude(CLAUDE_BODY, e["_now"])


def claude_dead(e):
    raise feeder.AuthFailure("claude: credential x carries no usable key", code="no_usable_key")


def test_after_a_confirmed_auth_failure_the_optional_fable_gauge_still_posts_stale_sr068(tmp_path):
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")
    rec0, _p, _f = cycle(env, {"claude": claude_ok}, NOW)
    assert "ai-usage-claude-weekly-fable" in rec0.by_id()
    rec, _f, _last = fail_until_confirmed(env, {"claude": claude_dead}, NOW + 60)
    by_id = rec.by_id()
    assert set(by_id) == {"ai-usage-claude-session", "ai-usage-claude-weekly",
                          "ai-usage-claude-weekly-fable"}, "the Fable band must not vanish"
    for body in by_id.values():
        assert stale_on_arrival(body)
    state = saved_state(env)
    assert state["ai-usage-claude-weekly-fable"]["auth_failed"] is True, "key kept, entry marked"


def test_the_fable_gauge_still_posts_after_a_following_network_failure_sr068(tmp_path):
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")

    def network(e):
        raise feeder.SourceFailure("claude: URLError")

    cycle(env, {"claude": claude_ok}, NOW)
    _rec, _f, last = fail_until_confirmed(env, {"claude": claude_dead}, NOW + 60)
    rec, _p, _f = cycle(env, {"claude": network}, last + 60)
    by_id = rec.by_id()
    assert "ai-usage-claude-weekly-fable" in by_id
    for body in by_id.values():
        assert stale_on_arrival(body)


def test_confirmed_then_network_stays_stale_on_arrival_sr068(tmp_path):
    """THE STICKY RULE: build_post re-posts a stored reading on ANY later failure,
    so without the marker a network blip would bring the old colour back."""
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    _rec, _f, last = fail_until_confirmed(env, {"codex": auth_dead}, NOW + 60)
    rec, _p, _f = cycle(env, {"codex": blip}, last + 60)
    assert stale_on_arrival(rec.bodies[0])
    rec2, _p, _f = cycle(env, {"codex": blip}, last + 120)
    assert stale_on_arrival(rec2.bodies[0]), "and it stays that way"


def test_a_network_failure_with_no_auth_failure_keeps_todays_ageing_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    for step in (60, 120, 180):
        rec, _p, _f = cycle(env, {"codex": blip}, NOW + step)
        assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(NOW)
        assert rec.bodies[0]["value"] == 66.0
    assert "auth_since" not in schedule_of(env, "codex")


def test_a_real_reading_recovers_a_confirmed_gauge_sr068(tmp_path):
    env = codex_env(tmp_path)
    cycle(env, {"codex": good_codex}, NOW)
    _rec, _f, last = fail_until_confirmed(env, {"codex": auth_dead}, NOW + 60)
    rec, _p, _f = cycle(env, {"codex": good_codex}, last + 60)
    assert rec.bodies[0]["observed_at"] == feeder.rfc3339_utc(last + 60)
    assert saved_state(env)["ai-usage-codex"]["value"] == 34.0
    assert "auth_since" not in schedule_of(env, "codex")


def test_a_gauge_never_seen_is_not_conjured_by_a_confirmed_failure_sr068(tmp_path):
    """Marking an optional gauge nobody has ever posted would make an
    'unavailable' Fable band appear out of nothing."""
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")
    rec, _f, _last = fail_until_confirmed(env, {"claude": claude_dead}, NOW)
    assert "ai-usage-claude-weekly-fable" not in rec.by_id()
    assert "ai-usage-claude-weekly-fable" not in saved_state(env)


def test_a_marker_is_not_a_reading_so_build_post_gives_the_stale_body_sr068():
    spec = [s for s in feeder.GAUGE_SPECS if s.key == "ai-usage-codex"][0]
    body, fresh = feeder.build_post(spec, None, {"auth_failed": True, "at": NOW}, NOW)
    assert stale_on_arrival(body) and fresh is False
    stored = {"value": 34.0, "observed_at": NOW - 60, "window_end": NOW + 3600,
              "window_seconds": 7 * 24 * 3600}
    assert not stale_on_arrival(feeder.build_post(spec, None, stored, NOW)[0])
    # The flag alone is enough even if the marker was somehow lost.
    flagged, _ = feeder.build_post(spec, None, stored, NOW, auth_confirmed=True)
    assert stale_on_arrival(flagged)
    # ... and never at the expense of a reading this very cycle.
    live, fresh = feeder.build_post(
        spec, feeder.Reading(10.0, NOW + 3600, 7 * 24 * 3600), stored, NOW, auth_confirmed=True)
    assert fresh and not stale_on_arrival(live)


def test_claude_mid_rotation_blip_does_not_grey_the_gauge_sr068(monkeypatch, tmp_path):
    """The reason for the confirmation span: the refresh unit rewrites the
    credential file, and a read in the middle can find a file with no key in it."""
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")
    creds = tmp_path / ".credentials.json"
    env["AI_USAGE_CLAUDE_CREDENTIALS"] = str(creds)
    monkeypatch.setattr(feeder, "http_json", lambda *a, **k: CLAUDE_BODY)
    readers = {"claude": feeder.read_claude}

    creds.write_text('{"claudeAiOauth":{"accessToken":"T1"}}', encoding="utf-8")
    cycle(env, readers, NOW)
    creds.write_text('{"claudeAiOauth":{}}', encoding="utf-8")                 # caught mid-rotation
    rec, _p, failures = cycle(env, readers, NOW + 60)
    assert not stale_on_arrival(rec.by_id()["ai-usage-claude-session"])
    assert any("no usable key" in line for line in failures)
    creds.write_text('{"claudeAiOauth":{"accessToken":"T2"}}', encoding="utf-8")   # rotation finished
    rec, _p, _f = cycle(env, readers, NOW + 120)
    assert rec.by_id()["ai-usage-claude-session"]["observed_at"] == feeder.rfc3339_utc(NOW + 120)
    assert "auth_since" not in schedule_of(env, "claude")


def test_a_lapsed_token_renewed_within_ten_minutes_never_greys_sr068(tmp_path):
    """The window measured on the hub (2026-10-12..21): the access token lapses,
    the feeder reads 401 every minute, the refresher renews it some minutes
    later. Nine minutes of 401s and then a success must leave the gauge in
    colour the whole time."""
    env = base_env(tmp_path, AI_USAGE_SOURCES="claude")
    cycle(env, {"claude": claude_ok}, NOW)
    for step in range(60, 600, 60):
        rec, _p, _f = cycle(env, {"claude": claude_dead}, NOW + step)
        assert rec.by_id()["ai-usage-claude-session"]["observed_at"] == feeder.rfc3339_utc(NOW)
    rec, _p, _f = cycle(env, {"claude": claude_ok}, NOW + 600)
    assert rec.by_id()["ai-usage-claude-session"]["observed_at"] == feeder.rfc3339_utc(NOW + 600)
    assert "ai-usage-claude-session" in saved_state(env) and \
        "auth_failed" not in saved_state(env)["ai-usage-claude-session"]


# ═══════════════════════════════════════════════════════════════════════════
# TC-1127 — a whole cycle with the new credentials writes nothing but the state
# (LLR-1047, SR-021)
# ═══════════════════════════════════════════════════════════════════════════

def test_a_whole_cycle_with_claude2_writes_only_the_state_file_sr067(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".claude-2").mkdir(parents=True)
    claude2 = home / ".claude-2" / ".credentials.json"
    claude2.write_text(json.dumps({"claudeAiOauth": {"accessToken": "C2-" + SENTINEL}}), encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    def fake_http_json(url, headers, timeout, data=None):
        return CLAUDE_BODY

    monkeypatch.setattr(feeder, "http_json", fake_http_json)
    env = base_env(state_dir, AI_USAGE_SOURCES="claude2",
                   AI_USAGE_CLAUDE2_CREDENTIALS=str(claude2))
    env["AI_USAGE_STATE_FILE"] = str(state_dir / "usage-state.json")
    env["STATE_DIRECTORY"] = str(state_dir)
    snapshot = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    rec, _posted, failures = cycle(env, {"claude2": feeder.read_claude2}, NOW)
    assert failures == [], failures
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == snapshot
    assert sorted(p.name for p in state_dir.iterdir()) == ["ledger.json", "usage-state.json"]
    assert SENTINEL not in (state_dir / "usage-state.json").read_text(encoding="utf-8")
    assert "ai-usage-claude2-weekly" in rec.by_id()


# ═══════════════════════════════════════════════════════════════════════════
# TC-1128 — the knobs are documented where operators look (LLR-1057)
# ═══════════════════════════════════════════════════════════════════════════

def test_env_example_documents_the_new_knobs_and_the_six_ring_example_sr067():
    text = (REPO / "stack" / ".env.example").read_text(encoding="utf-8")
    for knob in ("AI_USAGE_CLAUDE2_CREDENTIALS",):
        assert re.search(r"^%s=" % knob, text, re.M), knob
    assert "AI_USAGE_SOURCES=claude,codex,antigravity,opencode" in text
    # An absent knob still means the original three: the new sources are opt-in.
    assert re.search(r"^AI_USAGE_SOURCES=codex,claude,opencode$", text, re.M)


def test_config_reference_covers_every_ai_usage_knob_in_env_example_sr067():
    reference = (REPO / "docs" / "config-reference.md").read_text(encoding="utf-8")
    example = (REPO / "stack" / ".env.example").read_text(encoding="utf-8")
    knobs = set(re.findall(r"^(AI_USAGE_[A-Z0-9_]+)=", example, re.M))
    # The feeder's own plumbing knobs are documented in .env.example alone.
    plumbing = {"AI_USAGE_ENABLED", "AI_USAGE_USER", "AI_USAGE_USER_ACCOUNT",
                "AI_USAGE_FEED_URL", "AI_USAGE_FEED_TOKEN", "AI_USAGE_OPENCODE_AUTH"}
    missing = sorted(k for k in knobs - plumbing if k not in reference)
    assert not missing, missing
