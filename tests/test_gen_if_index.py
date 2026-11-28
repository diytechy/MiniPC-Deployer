"""The generated interface index in docs/interfaces.md (scripts/gen_if_index.py).

The committed-page test reads the registry with tomllib on its own and
looks for each id in the page, rather than asking the generator whether the
generator's output matches itself. The other tests run the generator against
temporary copies, so they never write the real page.
"""
import importlib.util
from pathlib import Path
import re
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen_if_index.py"
REGISTRY = ROOT / "docs" / "requirements" / "interfaces.toml"
DOC = ROOT / "docs" / "interfaces.md"


def _module():
    spec = importlib.util.spec_from_file_location("gen_if_index", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = _module()


def _block(text):
    return text.split(GEN.BEGIN, 1)[1].split(GEN.END, 1)[0]


def _toml_str(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _write_registry(path, rows):
    """Write an IF registry and a matching SR registry beside it; returns the SR path."""
    blocks, srs = [], {}
    for row in rows:
        blocks.append("\n".join([
            "[interface.{}]".format(row["id"]),
            "owner = " + _toml_str(row["owner"]),
            "consumers = [" + _toml_str(row["far"]) + "]",
            'channel = "file"',
            'version = "v1"',
            'status = "Drafted"',
            "notes = " + _toml_str(row["notes"]),
        ]))
        for sr in row["refs"]:
            srs.setdefault(sr, []).append(row["id"])
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    sr_path = path.with_name("srs.toml")
    sr_path.write_text("\n\n".join(
        "[requirement.{}]\nconstrains = [{}]".format(sr, ", ".join(_toml_str(i) for i in ifs))
        for sr, ifs in srs.items()) + "\n", encoding="utf-8")
    return sr_path


def _row(if_id, contract="A contract.", refs=("SR-001",)):
    return {"id": if_id, "owner": "CMP-001", "far": "external:y",
            "notes": "Contract: " + contract, "refs": list(refs)}


def _args(registry, sr_path, page):
    return ["--registry", str(registry), "--srs", str(sr_path), "--doc", str(page)]


@pytest.mark.smoke
def test_committed_page_indexes_every_registry_row_and_is_current():
    with open(REGISTRY, "rb") as handle:
        ids = list(tomllib.load(handle)["interface"])
    block = _block(DOC.read_text(encoding="utf-8"))
    indexed = re.findall(r"^\| \*\*(IF-\d+)\*\* \|", block, flags=re.MULTILINE)
    assert sorted(indexed) == sorted(ids), "regenerate: python scripts/gen_if_index.py"
    assert GEN.main(["--check"]) == 0


def test_check_reports_a_new_registry_row_and_writes_nothing(tmp_path):
    registry, page = tmp_path / "interfaces.toml", tmp_path / "interfaces.md"
    srs = _write_registry(registry, [_row("IF-001")])
    page.write_text("intro\n" + GEN.BEGIN + "\n" + GEN.END + "\nnotes\n", encoding="utf-8")
    assert GEN.main(_args(registry, srs, page)) == 0
    srs = _write_registry(registry, [_row("IF-001"), _row("IF-002")])
    before = page.read_bytes()
    assert GEN.main(["--check"] + _args(registry, srs, page)) == 1
    assert page.read_bytes() == before


def test_text_outside_the_markers_survives_byte_for_byte(tmp_path):
    registry, page = tmp_path / "interfaces.toml", tmp_path / "interfaces.md"
    srs = _write_registry(registry, [_row("IF-010"), _row("IF-002")])
    head, tail = "# Title\r\n\r\nprose | with a pipe\r\n", "\r\n## Notes\r\nkept\r\n"
    page.write_bytes((head + GEN.BEGIN + "\nstale\n" + GEN.END + tail).encode("utf-8"))
    assert GEN.main(_args(registry, srs, page)) == 0
    text = page.read_bytes().decode("utf-8")
    assert text.startswith(head + GEN.BEGIN) and text.endswith(GEN.END + tail)
    assert "stale" not in text
    assert text.index("IF-002") < text.index("IF-010"), "rows sort by number"


@pytest.mark.parametrize("page_text", [
    "no markers at all\n",
    GEN.END + "\n" + GEN.BEGIN + "\n",
    GEN.BEGIN + "\n" + GEN.END + "\n" + GEN.BEGIN + "\n" + GEN.END + "\n",
])
def test_missing_misordered_or_doubled_markers_fail_without_writing(tmp_path, page_text):
    registry, page = tmp_path / "interfaces.toml", tmp_path / "interfaces.md"
    srs = _write_registry(registry, [_row("IF-001")])
    page.write_text(page_text, encoding="utf-8")
    assert GEN.main(_args(registry, srs, page)) == 2
    assert page.read_text(encoding="utf-8") == page_text


def test_a_cell_cannot_break_the_table_row(tmp_path):
    long_code = "Run `" + "word " * 40 + "` and then more prose after the code span."
    registry = tmp_path / "interfaces.toml"
    srs = _write_registry(registry, [_row("IF-001", contract="x | y <path>\nnext line",
                                          refs=("SR-1", "SR-2")),
                                     _row("IF-002", contract=long_code)])
    rendered = GEN.render(GEN.load_rows(registry, srs))
    rows = rendered.splitlines()
    assert len(rows) == 4, "one header, one rule, one line per registry row"
    assert "x \\| y &lt;path> next line" in rows[2]
    assert "SR-1, SR-2" in rows[2]
    assert rows[3].count("`") % 2 == 0, "a truncated code span must not stay open"
    assert len(GEN.summary(long_code)) <= GEN.SUMMARY_CHARS + 2
