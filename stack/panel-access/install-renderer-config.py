#!/usr/bin/env python3
"""Validate and atomically install one nonsecret hub renderer config.

The bytes validated are the bytes installed. Errors never include source
contents, because a rejected legacy input may still contain a secret.
Also derives the panel's AI `gaugeRings` block from AI_USAGE_SOURCES (see
README.md, "Derived AI rings"). The SOURCE file is never modified.
Implements: SR-016, SR-017, SR-081, LLR-1121, LLR-1122, LLR-1123, LLR-1124, LLR-1125,
LLR-1734, LLR-1775.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile


VALIDATOR = Path(__file__).with_name("validate-panel-access.py")
SPEC = importlib.util.spec_from_file_location("validate_panel_access", VALIDATOR)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


# Mirrors USAGE_PROVIDER_ORDER in OfficeWallNaglight js/views/gauges.js; the
# tests read that file and compare, so drift fails there rather than here.
# The three Antigravity providers stand where Gemini's ring stood (Owner ruling
# 2026-11-22, D1 "Layout A"; the panel's WSN-128). `antigravityargon` stays in
# the ORDER because the panel's list still names it; no source derives it any
# more (below), so with `unlisted: "hide"` it is never drawn.
PROVIDER_ORDER = ("claude", "claude2", "codex", "grok", "antigravity", "antigravity3p",
                  "antigravityargon", "gemini", "opencode", "freellmapi")
SHIPPED_DEFAULT = {"slots": [], "unlisted": "append"}
MARKER = "derivedFrom"

# ONE SOURCE, TWO RINGS. The feeder's `antigravity` source posts one provider per
# Antigravity pool (ai_usage_feeder.py ANTIGRAVITY_BUCKETS): the Gemini pool and
# the Claude-and-GPT pool. Every other source is its own single provider.
# It was three until 2026-11-28: Argon's pool was folded into the Gemini pool on
# 2026-11-23 and its feeder row removed, so its slot would only ever have drawn a
# grey ring. The NagLight store keeps the last Argon gauge (NagLight has no
# delete); `unlisted: "hide"` is what keeps it off the wall.
SOURCE_PROVIDERS = {"antigravity": ("antigravity", "antigravity3p")}
# What tells the two apart on the glass (Owner ruling 2026-11-22, D2: "not
# letters"): both carry the Antigravity mark; the Claude+GPT ring adds very small
# Claude and OpenAI marks below it, Claude to the left. `antigravity3p` is a
# provider id, NOT a mark name, so every slot names the mark itself. The keys are
# the panel's own (`subMarks`: OfficeWallNaglight WSN-129, normalizeGaugeRings).
PROVIDER_SLOT = {
    "antigravity": {"mark": "antigravity"},
    "antigravity3p": {"mark": "antigravity", "subMarks": ["claude", "codex"]},
}

# THE WALL IS THREE RINGS, AND ONLY THESE (the Owner, 2026-11-28: "OpenCode can be
# dropped from display, then put Claude, Codex, and Antigravity all in a vertical
# line", and "I don't need to show the Antigravity based Claude / codex limit";
# HomeHub docs/AI_USAGE_METERS_CONCEPT_2026-11-28.md section 0). Every other
# provider a source posts -- OpenCode, the Claude+GPT pool, a second Claude
# account, Gemini -- is still read and kept in the feeder's ledger for the hub
# metrics page, and is left off the wall by `unlisted: "hide"`. The feeder's
# WALL_PROVIDERS says the same (asserted by test).
WALL_PROVIDERS = ("claude", "codex", "antigravity")


# The feeder is the authority on which sources run. Its enabled_sources() is
# loaded by path so the renderer cannot drift from it.
FEEDER_PATH = Path(__file__).resolve().parent.parent / "ai-usage" / "ai_usage_feeder.py"
_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
# VALUE is exactly one of: bare (no quotes, no backslash), one double-quoted
# string, one single-quoted string, with nothing outside the quotes.
_VALUE = re.compile(r"""^(?:[^"'\\]*|"[^"\\]*"|'[^'\\]*')$""")
# The keys the derivation reads must be printable ASCII (plus space and tab, which
# are trimmed): Python and systemd disagree about what other whitespace is.
_PLAIN = re.compile("^[" + chr(32) + "-" + chr(126) + chr(9) + "]*$")
TRIM = chr(32) + chr(9) + chr(13)  # exactly what systemd trims from an unquoted value
WS = TRIM + chr(10)  # ASCII whitespace only: blank/comment detection never uses str.strip()
_LOOSE_KEY = re.compile(r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=")
READ_KEYS = ("AI_USAGE_ENABLED", "AI_USAGE_SOURCES")


def _lines(env_text: str):
    return env_text.replace("\r\n", "\n").split("\n")


def whitelist_failure(env_text: str):
    """(line number, key or None) of the first line that is not blank, a comment
    (first non-space character # or ;) or a canonical column-0 NAME=VALUE with a
    VALUE of the three forms above; None when every line passes. Anything else
    (indent, export, space before =, backslash, multiline or stray quotes) can
    hide where an assignment really starts, so it is not parsed at all."""
    for number, line in enumerate(_lines(env_text), 1):
        if not line.strip(WS):
            continue
        if line.lstrip(WS)[:1] in ("#", ";"):
            # systemd continues a comment that ends in a backslash onto the next line.
            if chr(92) not in line:
                continue
            return number, None
        match = _LINE.match(line)
        if match and _VALUE.match(match.group(2)) and (
                match.group(1) not in READ_KEYS or _PLAIN.match(match.group(2))):
            continue
        loose = _LOOSE_KEY.match(line)
        return number, (loose.group(1) if loose else None)
    return None


def read_env(env_text: str, names):
    """{name: value} from the FINAL assignment of each NAME. Call only on text that
    passed whitelist_failure. An unquoted value is trimmed (as systemd delivers
    it); a quoted one is kept as written."""
    result = {}
    for line in _lines(env_text):
        match = _LINE.match(line)
        if not match or match.group(1) not in names:
            continue
        value = match.group(2).strip(TRIM)
        if value[:1] in ("'", '"'):
            value = value[1:-1]
        result[match.group(1)] = value
    return result


def feeder_sources(sources_value):
    """The feeder's own enabled_sources() for the value (None = knob unset)."""
    spec = importlib.util.spec_from_file_location("ai_usage_feeder_for_rings", FEEDER_PATH)
    feeder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(feeder)
    names = feeder.enabled_sources({} if sources_value is None else {"AI_USAGE_SOURCES": sources_value})
    listed = []
    for name in names:
        if name not in listed:
            listed.append(name)
    return listed


def source_providers(listed):
    """The ring providers the listed SOURCES post, in listed order: a source is its
    own provider unless SOURCE_PROVIDERS expands it (`antigravity` -> three)."""
    providers = []
    for name in listed:
        for provider in SOURCE_PROVIDERS.get(name, (name,)):
            if provider not in providers:
                providers.append(provider)
    return providers


def derive_rings(listed):
    """Build the gaugeRings block for usable source names (maybe an empty block).

    Only WALL_PROVIDERS become slots (LLR-1775), so a second Claude account is
    never on the wall and Claude never carries the "1" of a pair.

    Implements: SR-081, LLR-1121, LLR-1734, LLR-1775"""
    providers = [n for n in source_providers(listed) if n in WALL_PROVIDERS]
    ordered = [n for n in PROVIDER_ORDER if n in providers]
    ordered += [n for n in providers if n not in PROVIDER_ORDER]
    paired = "claude" in ordered and "claude2" in ordered
    slots = []
    for name in ordered:
        slot = {"provider": name}
        if name in ("claude", "claude2"):
            slot["mark"] = "claude"
            if paired:
                slot["badge"] = "1" if name == "claude" else "2"
        for key, value in PROVIDER_SLOT.get(name, {}).items():
            slot[key] = list(value) if isinstance(value, list) else value
        slots.append(slot)
    return {"slots": slots, "unlisted": "hide", MARKER: "AI_USAGE_SOURCES"}


def _no_constant(token):
    raise ValueError("non-finite number")


def serialise(source_text: str, document) -> bytes:
    """Re-serialise with the source's indentation and final newline. The result is
    value-faithful, not byte-faithful: non-ASCII is written as \\u escapes, line
    endings become LF and a BOM is dropped."""
    match = re.search(r"\n([ \t]+)\S", source_text)
    indent = match.group(1) if match else None
    text = json.dumps(document, indent=indent, ensure_ascii=True, allow_nan=False)
    if source_text.rstrip(" \t").endswith("\n"):
        text += "\n"
    return text.encode("ascii")


def derive(env_text: str, source_bytes: bytes, document) -> bytes:
    existing = document.get("gaugeRings")
    marked = isinstance(existing, dict) and MARKER in existing
    owned = "gaugeRings" not in document or marked or existing == SHIPPED_DEFAULT

    def put(block):
        if not owned:
            print("gaugeRings: Owner-written block in the source left as is; not derived")
            return source_bytes
        changed = dict(document)
        changed["gaugeRings"] = block
        out = serialise(source_bytes.decode("utf-8-sig"), changed)
        MODULE.validate(env_text, json.loads(out.decode("ascii"), parse_constant=_no_constant))
        return out

    def fail_safe(reason):
        # Never keep a stale derived block, never hide anything we cannot account for.
        print("gaugeRings: WARNING %s; installing the append default so every served ring shows"
              % reason)
        return put(dict(SHIPPED_DEFAULT))

    if "AI_USAGE_" in env_text:
        failure = whitelist_failure(env_text)
        if failure:
            return fail_safe("line %d (%s) is not in the canonical form, so assignment "
                             "boundaries are ambiguous" % (failure[0], failure[1] or "non-assignment line"))
    values = read_env(env_text, READ_KEYS)
    enabled = values.get("AI_USAGE_ENABLED", "")
    if enabled != "true":
        if enabled not in ("", "false"):
            print("gaugeRings: AI_USAGE_ENABLED is not exactly true or false; not derived")
        return source_bytes
    raw = values.get("AI_USAGE_SOURCES")
    try:
        listed = feeder_sources(raw)
    except (SystemExit, Exception) as error:  # noqa: BLE001 - the feeder refuses or is absent
        return fail_safe("the feeder's source list could not be resolved (%s)" % type(error).__name__)
    return put(derive_rings(listed))


def render(env_text: str, source_bytes: bytes, document) -> bytes:
    """The bytes to install: the source itself unless a derivation applies, and
    the source itself again if the derivation fails for ANY reason (a derivation
    problem must never abort firstboot)."""
    try:
        return derive(env_text, source_bytes, document)
    except Exception:  # noqa: BLE001 - deliberate: fall back, never abort
        print("gaugeRings: WARNING derivation failed; installing the source config unchanged")
        return source_bytes


def install(env_path: Path, source: Path, destination: Path) -> None:
    """Validate source against hub policy, then atomically install it 0644."""
    env_text = env_path.read_text(encoding="utf-8-sig")
    source_bytes = source.read_bytes()
    document = json.loads(source_bytes.decode("utf-8-sig"))
    MODULE.validate(env_text, document)
    source_bytes = render(env_text, source_bytes, document)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".config.json.", dir=str(destination.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(source_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, destination)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        install(args.env, args.source, args.destination)
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        raise SystemExit("hub renderer config rejected; no configuration values were printed")
    print("PASS hub renderer config is nonsecret and policy-matched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
