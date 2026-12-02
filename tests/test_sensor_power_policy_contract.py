"""LLR-1127: the camera hierarchy's truth table, held to one fixture.

TC-1222 asserts this repo's REAL power policy (wall-sensor-power-policy.py)
against the `keepAwake` column of tests/fixtures/sensing-hierarchy-v1.json. The
column is the INTENDED rule: the CPU stays awake only for a camera wake source
that is actually in effect (motion or face-shape presence under a consented
camera). TC-1223 asserts the fixture is byte-identical to the copy in
OfficeWallNaglight, whose own tests (tests/settings-sensing-hierarchy.test.mjs
and tests/sensors/test_sensing_hierarchy_fixture.py) assert that repo's
renderer and sensor service against the same file.

RULED (open question Q5, answered by the Owner on 2026-10-13: "This also should
follow Panel_Kiosk_State.md"): the power policy follows the settings hierarchy.
A panel with only face unlock ticked (camera on and consented, face-shape
presence and motion off) is no longer kept awake, because face unlock sits under
attention under face-shape presence and is not a wake source. The two rows that
were xfail(strict, 'Q5') are ordinary passing rows.

SR-192 / LLR-1694 (TC-1979..TC-1981, at the end of this file): the office PC
link is one more configured wake input. With the link's authorized_keys a
non-empty regular file every row answers true; without it every row answers
its fixture value, unchanged; an invalid config is unknown either way.
"""

import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack/autoinstall/wall"
FIXTURE_PATH = ROOT / "tests/fixtures/sensing-hierarchy-v1.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
# Sibling resolution honours OWN_REPO so a worktree can point at its own panel
# checkout (precedent: TOUCH_APP_REPO in test_touch_filter_release.py).
OWN_REPO = Path(os.environ.get("OWN_REPO") or ROOT.parent / "OfficeWallNaglight")


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(WALL / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


POLICY = load_script("wall_sensor_power_policy_contract", "wall-sensor-power-policy.py")


def only_face_unlock_ticked(inputs):
    """The former Q5 rows: a consented camera whose only wake tick is face unlock."""
    return (inputs["cameraEnabled"] and inputs["cameraConsentVersion"] == 1
            and inputs["faceLoginEnabled"]
            and not inputs["presenceFace"] and not inputs["presenceMotion"])


def row_id(row):
    i = row["inputs"]
    return "cam{}-consent{}-motion{}-face{}-attn{}-unlock{}".format(
        *(int(i[k]) for k in ("cameraEnabled", "cameraConsentVersion", "presenceMotion",
                              "presenceFace", "attentionEnabled", "faceLoginEnabled")))


def stored_config(inputs):
    # `bluetoothEnabled` is held false by the fixture: it is not part of the hierarchy.
    return {"schemaVersion": 2, **inputs, **FIXTURE["held"]}


@pytest.mark.parametrize("row", [pytest.param(row, id=row_id(row)) for row in FIXTURE["rows"]])
def test_keep_awake_matches_fixture_tc1222(row):
    assert POLICY.keep_awake(stored_config(row["inputs"])) is row["keepAwake"]


def test_fixture_is_the_full_table_tc1222():
    assert len(FIXTURE["rows"]) == 64
    assert FIXTURE["held"] == {"bluetoothEnabled": False}
    assert all(type(row["keepAwake"]) is bool for row in FIXTURE["rows"])
    # The former Q5 rows (attention is free; camera and consent on; motion and
    # face-shape off): all expect false now.
    q5 = [row for row in FIXTURE["rows"] if only_face_unlock_ticked(row["inputs"])]
    assert len(q5) == 2 and all(row["keepAwake"] is False for row in q5)


def test_cli_face_unlock_alone_is_not_kept_awake_tc1222(tmp_path, capsys):
    """The path wall-sleep.sh uses: main() on a config file."""
    cfg = tmp_path / "sensor.json"
    cfg.write_text(json.dumps({
        "schemaVersion": 2, "cameraEnabled": True, "cameraConsentVersion": 1,
        "presenceFace": False, "presenceMotion": False, "faceLoginEnabled": True,
        "bluetoothEnabled": False}), encoding="utf-8")
    assert POLICY.main(["policy", str(cfg)]) == 0
    assert capsys.readouterr().out == "KEEP_AWAKE=false\n"


def test_fixture_byte_identical_tc1223():
    sibling = OWN_REPO / "tests/fixtures/sensing-hierarchy-v1.json"
    if not sibling.is_file():
        pytest.skip("OfficeWallNaglight checkout not found; set OWN_REPO")
    assert hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest() == hashlib.sha256(sibling.read_bytes()).hexdigest()
    assert FIXTURE_PATH.read_bytes() == sibling.read_bytes()


# ── SR-192 / LLR-1694: the office PC link is a configured wake input ─────────
# TC-1979..TC-1981. The link's presence wakes a dark panel through the one
# presence state, so the policy also answers true when the link is configured:
# its authorized_keys (the artifact firstboot writes only for a valid key) is a
# non-empty regular file. The 64-row fixture is the camera hierarchy with the
# link absent and does not change.

# The office PC link's shared fixture (v2 since 2026-11-21; v1's is deleted):
# only its authorized_keys prefix and path are read here, unchanged from v1.
DEVPC_FIXTURE = json.loads((ROOT / "tests/fixtures/devpc-link-v2.json").read_text(encoding="utf-8"))
KEY_LINE = DEVPC_FIXTURE["constants"]["authorizedKeysPrefix"] + "ssh-ed25519 " + "A" * 68 + " devpc-link\n"
NOTHING_CONFIGURED = {"schemaVersion": 2, "cameraEnabled": False, "cameraConsentVersion": 0,
                      "presenceFace": False, "presenceMotion": False, "faceLoginEnabled": False,
                      "bluetoothEnabled": False}


def write_keys(path, kind):
    if kind == "empty":
        path.write_text("", encoding="utf-8")
    elif kind == "non-empty":
        path.write_text(KEY_LINE, encoding="utf-8")
    elif kind == "directory":
        path.mkdir()
    return path


def run_cli(capsys, *argv):
    assert POLICY.main(["policy", *argv]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("row", [pytest.param(row, id=row_id(row)) for row in FIXTURE["rows"]])
def test_tc1979_every_row_without_the_link_is_unchanged_and_with_it_awake(row):
    config = stored_config(row["inputs"])
    assert POLICY.keep_awake(config, link_configured=False) is row["keepAwake"]
    assert POLICY.keep_awake(config, link_configured=True) is True


def test_tc1979_the_default_keys_path_is_the_contracts():
    assert POLICY.DEVPC_KEYS == DEVPC_FIXTURE["constants"]["authorizedKeysPath"]


@pytest.mark.parametrize("kind,expected", [("missing", "false"), ("empty", "false"),
                                           ("non-empty", "true"), ("directory", "false")])
def test_tc1980_the_cli_reads_the_link_keys_file(tmp_path, capsys, kind, expected):
    keys = write_keys(tmp_path / "authorized_keys", kind)
    config = tmp_path / "sensor.json"
    config.write_text(json.dumps(NOTHING_CONFIGURED), encoding="utf-8")
    assert run_cli(capsys, "--devpc-keys", str(keys), str(config)) == "KEEP_AWAKE=%s\n" % expected
    assert run_cli(capsys, str(config), "--devpc-keys", str(keys)) == "KEEP_AWAKE=%s\n" % expected


def test_tc1980_the_one_argument_form_reads_the_real_path(tmp_path, capsys, monkeypatch):
    """wall-sleep.sh's three call sites pass the config alone."""
    config = tmp_path / "sensor.json"
    config.write_text(json.dumps(NOTHING_CONFIGURED), encoding="utf-8")
    monkeypatch.setattr(POLICY, "DEVPC_KEYS", str(write_keys(tmp_path / "authorized_keys", "non-empty")))
    assert run_cli(capsys, str(config)) == "KEEP_AWAKE=true\n"
    monkeypatch.setattr(POLICY, "DEVPC_KEYS", str(tmp_path / "absent"))
    assert run_cli(capsys, str(config)) == "KEEP_AWAKE=false\n"


@pytest.mark.parametrize("argv", [(), ("a", "b"), ("--devpc-keys",), ("cfg", "--devpc-keys"),
                                  ("--devpc-keys", "k")])
def test_tc1980_any_other_command_line_is_unknown(capsys, argv):
    assert run_cli(capsys, *argv) == "KEEP_AWAKE=unknown\n"


@pytest.mark.parametrize("text", [
    None,                                                   # missing
    "{",                                                    # not JSON
    json.dumps(dict(NOTHING_CONFIGURED, schemaVersion=1)),  # unsupported
    json.dumps(dict(NOTHING_CONFIGURED, cameraEnabled=1)),  # not a boolean
    json.dumps(dict(NOTHING_CONFIGURED, cameraConsentVersion=2)),
    "[]",
])
def test_tc1981_an_invalid_sensor_config_is_unknown_with_or_without_the_link(tmp_path, capsys, text):
    config = tmp_path / "sensor.json"
    if text is not None:
        config.write_text(text, encoding="utf-8")
    for kind in ("missing", "non-empty"):
        keys = tmp_path / ("keys-" + kind)
        if not keys.exists():
            write_keys(keys, kind)
        assert run_cli(capsys, "--devpc-keys", str(keys), str(config)) == "KEEP_AWAKE=unknown\n"
    if text is not None and text != "{":
        with pytest.raises(ValueError):
            POLICY.keep_awake(json.loads(text), link_configured=True)
