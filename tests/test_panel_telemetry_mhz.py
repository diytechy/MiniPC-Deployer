"""The panel's CPU frequency is recorded in MHz (SR-030, SR-122; LLR-1801, LLR-1802).

WHY THIS EXISTS. The kernel gives scaling_cur_freq in kHz. The panel's
collector passed the raw numbers on under `cpufreq_mhz`, so every panel record
and the hub's 5-minute snapshot (`mhz_max`) read 1,000 times too high
(500016 "MHz" on 2026-11-29). The hub's own collector already divided by 1000.

The collector now converts at the source and its records say schema 2; the
hub's summary still reads a schema-1 record from a panel not yet updated, whose
values above 100,000 are kHz.

Verifies: TC-2311 (LLR-1801), TC-2312 (LLR-1802)
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack" / "autoinstall" / "wall"
MON = ROOT / "stack" / "monitoring"
sys.path.insert(0, str(MON))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


core = _load("panel_telemetry_core", WALL / "panel_telemetry_core.py")
ptel = _load("panel_telemetry_mhz", WALL / "panel-telemetry.py")
hm = _load("homehub_metrics_mhz", MON / "homehub-metrics.py")


# -- TC-2311: the collector records MHz (LLR-1801) ---------------------------

def _fake_cpus(tmp_path, values):
    for i, value in enumerate(values):
        d = tmp_path / ("cpu%d" % i) / "cpufreq"
        d.mkdir(parents=True)
        (d / "scaling_cur_freq").write_text(value, encoding="utf-8")
    return str(tmp_path / "cpu[0-9]*" / "cpufreq" / "scaling_cur_freq")


def test_tc2311_read_cpufreq_gives_whole_mhz_llr1801(tmp_path, monkeypatch):
    monkeypatch.setattr(ptel, "CPUFREQ_GLOB", _fake_cpus(tmp_path, ["2700000\n", "800499\n"]))
    assert ptel.read_cpufreq() == [2700, 800]


def test_tc2311_an_unreadable_frequency_stays_none_llr1801(tmp_path, monkeypatch):
    monkeypatch.setattr(ptel, "CPUFREQ_GLOB", _fake_cpus(tmp_path, ["2700000", "not a number"]))
    assert ptel.read_cpufreq() == [2700, None]


def test_tc2311_the_record_is_schema_2_and_names_its_frequency_unit_llr1801():
    rec = core.build_record(ts_utc="2026-12-03T00:00:00Z", mono_s=1.0, boot_id="b", session_id="s",
                            cpu_pct=1.0, sensors=[], gpu={}, cooling=[], cpufreq_mhz=[2700],
                            kiosk=[], presentation=None)
    assert core.SCHEMA_VERSION == 2 and rec["v"] == 2
    assert rec["units"]["cpufreq"] == "mhz"
    assert rec["cpufreq_mhz"] == [2700]


# -- TC-2312: the hub reads both schemas as MHz (LLR-1802) -------------------

def _panel(tele):
    return hm.summarise_panel({"v": 1, "now": 1, "telemetry": tele})["telemetry"]["mhz_max"]


def test_tc2312_a_schema_2_record_is_already_mhz_llr1802():
    assert _panel({"v": 2, "cpufreq_mhz": [2700, 1200]}) == 2700


def test_tc2312_a_schema_1_record_in_khz_is_converted_llr1802():
    assert _panel({"v": 1, "cpufreq_mhz": [2700000, 1200000]}) == 2700
    assert _panel({"cpufreq_mhz": [500016]}) == 500     # no `v`: an old record


def test_tc2312_a_schema_1_record_already_in_mhz_is_left_alone_llr1802():
    # The existing TC-1497 fixture: values a real kHz reading can never take.
    assert _panel({"v": 1, "cpufreq_mhz": [800, 1800]}) == 1800


def test_tc2312_no_frequency_gives_none_llr1802():
    assert _panel({"v": 2, "cpufreq_mhz": [None]}) is None
