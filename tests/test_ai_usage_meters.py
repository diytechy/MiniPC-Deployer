"""The AI usage meters wall, feeder half (HomeHub docs/AI_USAGE_METERS_CONCEPT_2026-11-28.md).

Implements tests: TC-2280 (the Codex 5-hour gauge behind the racetrack), TC-2281
(the banked-resets corner badge), TC-2282 (OpenCode's rolling bucket, ledger
only), TC-2283 (the ledger beside the state file), TC-2284 (the shape watcher).
Covers LLR-1770..LLR-1774. The ring derivation's half (LLR-1775, TC-2285) is in
tests/test_gauge_rings_derivation.py.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "stack" / "ai-usage" / "ai_usage_feeder.py"
_spec = importlib.util.spec_from_file_location("ai_usage_feeder_meters", MODULE_PATH)
feeder = importlib.util.module_from_spec(_spec)
sys.modules["ai_usage_feeder_meters"] = feeder
_spec.loader.exec_module(feeder)

# Observed on the hub 2026-11-20 (plan `plus`), with the banked resets the Owner
# saw on 2026-11-28 ("2").
CODEX_PLUS = {
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 26, "windowDurationMins": 300, "resetsAt": 1795231170},
        "secondary": {"usedPercent": 11, "windowDurationMins": 10080, "resetsAt": 1795569253},
        "planType": "plus"},
    "rateLimitResetCredits": {"availableCount": 2, "credits": []},
}
NOW = 1795224098

OPENCODE_BODY = {"usage": {
    "rolling": {"status": "ok", "percent": 7, "resetsAt": "2026-11-21T03:00:00.000Z"},
    "weekly": {"status": "ok", "percent": 58, "resetsAt": "2026-11-23T00:00:00.000Z"},
    "monthly": {"status": "ok", "percent": 89, "resetsAt": "2026-12-10T00:11:19.000Z"}}}


def copy(doc):
    return json.loads(json.dumps(doc))


# ── TC-2280: the Codex 5-hour gauge ────────────────────────────────────────

def test_tc2280_the_five_hour_window_is_its_own_gauge_and_never_the_weekly():
    out = feeder.parse_codex(CODEX_PLUS, NOW)
    assert out["ai-usage-codex"].percent == 11.0
    session = out["ai-usage-codex-session"]
    assert session.percent == 26.0
    assert session.window_seconds == 300 * 60 and session.window_end == 1795231170
    assert session.badge is None


def test_tc2280_a_plan_without_a_five_hour_window_posts_no_session_gauge():
    payload = copy(CODEX_PLUS)
    payload["rateLimits"]["primary"] = None
    assert set(feeder.parse_codex(payload, NOW)) == {"ai-usage-codex"}


@pytest.mark.parametrize("bad", [{"usedPercent": 101}, {"usedPercent": True},
                                 {"resetsAt": 1795220000}, {"resetsAt": None}])
def test_tc2280_an_unusable_five_hour_bucket_costs_the_weekly_nothing(bad):
    payload = copy(CODEX_PLUS)
    payload["rateLimits"]["primary"].update(bad)
    sink = {}
    token = feeder._SHAPE_SINK.set(sink)
    try:
        out = feeder.parse_codex(payload, NOW)
    finally:
        feeder._SHAPE_SINK.reset(token)
    assert set(out) == {"ai-usage-codex"} and out["ai-usage-codex"].percent == 11.0
    assert sink["refusals"], "the refusal reached the shape watcher"


def test_tc2280_the_session_gauge_is_optional_and_sorts_after_the_weekly():
    keys = [s.key for s in feeder.GAUGE_SPECS]
    spec = feeder.GAUGE_SPECS[keys.index("ai-usage-codex-session")]
    assert spec.optional and spec.source == "codex"
    assert keys.index("ai-usage-codex") < keys.index("ai-usage-codex-session")
    assert "ai-usage-codex" < "ai-usage-codex-session"


# ── TC-2281: the banked-resets badge ───────────────────────────────────────

@pytest.mark.parametrize("count,badge", [(2, "↺2"), (1, "↺1"), (99, "↺99"),
                                         (150, "↺99+"), (0, None), (-1, None),
                                         (True, None), (2.0, None), ("2", None), (None, None)])
def test_tc2281_the_badge_is_the_vendors_whole_count_or_nothing(count, badge):
    payload = copy(CODEX_PLUS)
    payload["rateLimitResetCredits"]["availableCount"] = count
    assert feeder.codex_resets_badge(payload) == badge
    assert feeder.parse_codex(payload, NOW)["ai-usage-codex"].badge == badge


def test_tc2281_the_badge_rides_a_fresh_body_only_and_within_the_cap():
    spec = feeder.GAUGE_SPECS[0]
    reading = feeder.parse_codex(CODEX_PLUS, NOW)["ai-usage-codex"]
    body, fresh = feeder.build_post(spec, reading, None, NOW)
    assert fresh and body["badge"] == "↺2"
    stored = {"value": 11.0, "observed_at": NOW - 60, "window_end": 1795569253,
              "window_seconds": 10080 * 60}
    stale, fresh = feeder.build_post(spec, None, stored, NOW)
    assert not fresh and "badge" not in stale, "an old count is not today's count"
    unavailable = feeder.build_gauge(spec, 0.0, None, None, None, badge="↺2")
    assert "badge" not in unavailable
    long = feeder.build_gauge(spec, 11.0, NOW, 1795569253, 10080 * 60, badge="x" * 9)
    assert "badge" not in long
    assert len("↺99+") <= feeder.BADGE_RUNE_LIMIT


def test_tc2281_spend_is_never_a_badge():
    payload = copy(CODEX_PLUS)
    payload["rateLimitResetCredits"]["availableCount"] = 0
    payload["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": False, "balance": "12.40"}
    assert feeder.parse_codex(payload, NOW)["ai-usage-codex"].badge is None


# ── TC-2282: OpenCode's rolling bucket, for the ledger only ────────────────

def test_tc2282_rolling_is_read_with_its_reset_and_no_length():
    out = feeder.parse_opencode(OPENCODE_BODY, NOW)     # 2026-11-21 01:21 UTC
    rolling = out[feeder.OPENCODE_ROLLING_KEY]
    assert rolling.percent == 7.0 and rolling.window_seconds is None
    assert rolling.window_end == 1795230000
    assert feeder.OPENCODE_ROLLING_KEY not in {s.key for s in feeder.GAUGE_SPECS}


@pytest.mark.parametrize("bucket", [None, {"status": "weird", "percent": 1},
                                    {"status": "ok", "percent": 120},
                                    {"status": "ok", "percent": 3, "resetsAt": "2026-11-20T00:00:00Z"}])
def test_tc2282_an_unusable_rolling_bucket_costs_the_posted_buckets_nothing(bucket):
    body = copy(OPENCODE_BODY)
    body["usage"]["rolling"] = bucket
    out = feeder.parse_opencode(body, NOW)
    assert set(out) == {"ai-usage-opencode-weekly", "ai-usage-opencode-monthly"}


def test_tc2282_rolling_alone_is_still_no_usable_bucket():
    body = {"usage": {"rolling": OPENCODE_BODY["usage"]["rolling"]}}
    with pytest.raises(feeder.SourceFailure):
        feeder.parse_opencode(body, NOW)


# ── TC-2283: the ledger ────────────────────────────────────────────────────

def env_for(tmp_path, sources):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return {
        "AI_USAGE_ENABLED": "true",
        "AI_USAGE_SOURCES": sources,
        "AI_USAGE_STATE_FILE": str(state / "usage-state.json"),
        "STATE_DIRECTORY": str(state),
        "_identity": "108000000000000000001",
        "_feed_url": "http://127.0.0.1:8787/api/feed",
    }


def poster(posted):
    def post(body, url, env, timeout):
        posted.append(body)
        return True, "HTTP 200"
    return post


def ledger_of(env):
    path = Path(env["AI_USAGE_STATE_FILE"]).parent / "ledger.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_tc2283_every_meter_read_is_in_the_ledger_and_marked_for_the_wall(tmp_path):
    env = env_for(tmp_path, "codex,opencode")
    posted = []
    feeder.run_cycle(env, now=1795224098, poster=poster(posted), readers={
        "codex": lambda e: feeder.parse_codex(CODEX_PLUS, 1795224098),
        "opencode": lambda e: feeder.parse_opencode(OPENCODE_BODY, 1795224098),
    })
    ledger = ledger_of(env)
    meters = ledger["meters"]
    assert set(meters) == {"ai-usage-codex", "ai-usage-codex-session", "ai-usage-opencode-weekly",
                           "ai-usage-opencode-monthly", "ai-usage-opencode-rolling"}
    assert meters["ai-usage-codex"]["wall"] is True and meters["ai-usage-codex"]["badge"] == "↺2"
    assert meters["ai-usage-codex"]["left"] == 89.0 and meters["ai-usage-codex"]["consumed"] == 11.0
    assert meters["ai-usage-codex-session"]["wall"] is True
    assert meters["ai-usage-opencode-weekly"]["wall"] is False
    rolling = meters["ai-usage-opencode-rolling"]
    assert rolling["label"] == "OpenCode rolling" and "window_seconds" not in rolling
    assert rolling["provider"] == "opencode" and rolling["source"] == "opencode"
    # The rolling meter is never posted: NagLight caps gauges and cannot delete one.
    assert "ai-usage-opencode-rolling" not in {b["id"] for b in posted}
    assert {b["id"] for b in posted} >= {"ai-usage-codex", "ai-usage-codex-session"}


def test_tc2283_an_unread_meter_keeps_its_last_row_and_a_disabled_source_is_dropped(tmp_path):
    env = env_for(tmp_path, "codex,opencode")
    readers = {"codex": lambda e: feeder.parse_codex(CODEX_PLUS, 1795224098),
               "opencode": lambda e: feeder.parse_opencode(OPENCODE_BODY, 1795224098)}
    feeder.run_cycle(env, now=1795224098, poster=poster([]), readers=readers)
    first = ledger_of(env)["meters"]["ai-usage-opencode-weekly"]

    def broken(e):
        raise feeder.SourceFailure("opencode: no usage object in body")
    later = 1795224098 + 3600
    env2 = dict(env)
    feeder.run_cycle(env2, now=later, poster=poster([]), readers={
        "codex": lambda e: feeder.parse_codex(CODEX_PLUS, later), "opencode": broken})
    assert ledger_of(env2)["meters"]["ai-usage-opencode-weekly"] == first

    env3 = dict(env, AI_USAGE_SOURCES="codex")
    feeder.run_cycle(env3, now=later + 3600, poster=poster([]), readers={
        "codex": lambda e: feeder.parse_codex(CODEX_PLUS, later + 3600)})
    assert not any(k.startswith("ai-usage-opencode") for k in ledger_of(env3)["meters"])


def test_tc2283_the_ledger_goes_through_the_write_guard(tmp_path, monkeypatch):
    calls = []
    real = feeder.open_for_write

    def spy(path, owned, root):
        calls.append((path, owned, root))
        return real(path, owned, root)
    monkeypatch.setattr(feeder, "open_for_write", spy)
    env = env_for(tmp_path, "codex")
    feeder.run_cycle(env, now=NOW, poster=poster([]), readers={
        "codex": lambda e: feeder.parse_codex(CODEX_PLUS, NOW)})
    ledger = str(Path(env["AI_USAGE_STATE_FILE"]).parent / "ledger.json")
    assert (ledger + ".tmp", ledger, env["STATE_DIRECTORY"]) in calls
    assert feeder.writable_path_verdict(ledger + ".tmp", ledger, env["STATE_DIRECTORY"]) is None
    # The guard still refuses the ledger anywhere outside the state directory.
    outside = str(tmp_path / "elsewhere" / "ledger.json")
    assert feeder.writable_path_verdict(outside + ".tmp", outside, env["STATE_DIRECTORY"])


def test_tc2283_a_ledger_that_cannot_be_written_is_a_named_failure_not_a_crash(tmp_path, monkeypatch):
    def refuse(ledger, path, root):
        raise PermissionError("REFUSED: test")
    monkeypatch.setattr(feeder, "save_ledger", refuse)
    env = env_for(tmp_path, "codex")
    posted, failures = feeder.run_cycle(env, now=NOW, poster=poster([]), readers={
        "codex": lambda e: feeder.parse_codex(CODEX_PLUS, NOW)})
    assert any(f.startswith("ledger ") for f in failures)
    assert any(key == "ai-usage-codex" and ok for key, _fresh, ok in posted)


# ── TC-2284: the shape watcher ─────────────────────────────────────────────

def test_tc2284_the_first_sighting_records_silently():
    entry, changes = feeder.shape_changes("codex", None, feeder.answer_shape(CODEX_PLUS), [])
    assert changes == []
    assert entry["paths"]["rateLimitResetCredits.availableCount"] == ["number"]


def test_tc2284_null_turning_non_null_is_reported_once_with_no_value():
    before = {"a": {"duet_credit": None, "x": 1}}
    after = {"a": {"duet_credit": {"cents": 1234}, "x": 1}}
    entry, _ = feeder.shape_changes("claude", None, feeder.answer_shape(before), [])
    entry, changes = feeder.shape_changes("claude", entry, feeder.answer_shape(after), [])
    text = "; ".join(changes)
    assert "a.duet_credit null->object" in text and "a.duet_credit.cents" in text
    assert "1234" not in text
    entry, again = feeder.shape_changes("claude", entry, feeder.answer_shape(after), [])
    assert again == []
    # Going back to null is a type it has had: not news.
    entry, back = feeder.shape_changes("claude", entry, feeder.answer_shape(before), [])
    assert back == []


def test_tc2284_a_bucket_that_disappears_is_reported_once_argons_case():
    def usage(*ids):
        return {"groups": [{"buckets": [{"id": i, "window": "weekly", "remaining_fraction": 0.5}
                                        for i in ids]}]}
    entry, _ = feeder.shape_changes("antigravity", None,
                                    feeder.answer_shape(usage("gemini-weekly", "argon-weekly")), [])
    entry, changes = feeder.shape_changes("antigravity", entry,
                                          feeder.answer_shape(usage("gemini-weekly")), [])
    assert len(changes) == 1 and changes[0].startswith("gone groups[].buckets[argon-weekly]")
    entry, again = feeder.shape_changes("antigravity", entry, feeder.answer_shape(usage("gemini-weekly")), [])
    assert again == []
    entry, new = feeder.shape_changes("antigravity", entry,
                                      feeder.answer_shape(usage("gemini-weekly", "nova-weekly")), [])
    assert any(c.startswith("new groups[].buckets[nova-weekly]") for c in new)


def test_tc2284_a_child_of_a_null_parent_is_not_gone():
    with_window = {"rateLimits": {"secondary": {"usedPercent": 3, "resetsAt": 1}}}
    no_window = {"rateLimits": {"secondary": None}}
    entry, _ = feeder.shape_changes("codex", None, feeder.answer_shape(with_window), [])
    entry, changes = feeder.shape_changes("codex", entry, feeder.answer_shape(no_window), [])
    assert changes == []


def test_tc2284_a_new_refusal_reason_is_reported_once_whatever_its_numbers():
    entry, _ = feeder.shape_changes("antigravity", None, {"": "object"}, [])
    reason = feeder.refusal_reason("antigravity 3p-weekly: reset 1970-01-01T00:00:00Z is in the past (by 1764000000 s)")
    entry, changes = feeder.shape_changes("antigravity", entry, {"": "object"}, [reason])
    assert changes == ["refused for a new reason: %s" % reason]
    assert "1764000000" not in reason and "(" not in reason
    again = feeder.refusal_reason("antigravity 3p-weekly: reset 1970-01-02T00:00:00Z is in the past (by 5 s)")
    assert again == reason
    entry, changes = feeder.shape_changes("antigravity", entry, {"": "object"}, [again])
    assert changes == []


def test_tc2284_a_cycle_logs_one_line_per_changed_source_and_survives_a_restart(tmp_path):
    env = env_for(tmp_path, "codex")
    feeder.run_cycle(env, now=NOW, poster=poster([]), readers={
        "codex": lambda e: (feeder.note_shape(CODEX_PLUS), feeder.parse_codex(CODEX_PLUS, NOW))[1]})
    assert not [n for n in env.get("_notes", []) if n.startswith("shape changed")]
    changed = copy(CODEX_PLUS)
    changed["rateLimits"]["duetCredit"] = {"remaining": 5}
    env2 = dict(env, _notes=[])
    later = NOW + 600
    feeder.run_cycle(env2, now=later, poster=poster([]), readers={
        "codex": lambda e: (feeder.note_shape(changed), feeder.parse_codex(changed, later))[1]})
    lines = [n for n in env2["_notes"] if n.startswith("shape changed")]
    assert len(lines) == 1 and lines[0].startswith("shape changed: codex: new rateLimits.duetCredit")
    assert "5" not in lines[0].split("new ", 1)[1].replace("rateLimits", "")
    log = ledger_of(env2)["shape_changes"]
    assert log[-1]["source"] == "codex" and "duetCredit" in log[-1]["what"]
    # A new process, the same state file: not logged again.
    env3 = dict(env, _notes=[])
    feeder.run_cycle(env3, now=later + 600, poster=poster([]), readers={
        "codex": lambda e: (feeder.note_shape(changed), feeder.parse_codex(changed, later + 600))[1]})
    assert not [n for n in env3["_notes"] if n.startswith("shape changed")]


def test_tc2284_a_null_answer_records_no_shape():
    sink = {}
    token = feeder._SHAPE_SINK.set(sink)
    try:
        feeder.note_shape(None)
    finally:
        feeder._SHAPE_SINK.reset(token)
    assert "shape" not in sink


def test_tc2284_a_stored_shape_entry_is_validated_on_load(tmp_path):
    path = tmp_path / "usage-state.json"
    path.write_text(json.dumps({feeder.SHAPES_KEY: {
        "codex": {"paths": {"a": ["number", 3], "b": "x"}, "gone": ["a", "zz"], "refusals": ["r", 4]},
        "nosuchsource": {"paths": {"a": ["number"]}}}}), encoding="utf-8")
    shapes = feeder.load_state(str(path), NOW)[feeder.SHAPES_KEY]
    assert shapes == {"codex": {"paths": {"a": ["number"]}, "gone": ["a"], "refusals": ["r"]}}


def test_tc2284_every_reader_hands_its_answer_to_the_watcher():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for reader in ("def read_codex", "def _read_claude_account", "def read_gemini",
                   "def read_opencode", "def read_antigravity"):
        body = source.split(reader, 1)[1].split("\ndef ", 1)[0]
        assert "note_shape(" in body, reader
