#!/usr/bin/env python3
"""Generate the interface index in docs/interfaces.md from the IF registry.

ONE RESPONSIBILITY: splice one table row per row of
`docs/requirements/interfaces.toml` between the GENERATED IF INDEX markers in
`docs/interfaces.md`, so the page's index cannot drift from the registry.

WHY IT EXISTS. The page calls itself "the thin, human-readable index" over the
registry, and it was kept by hand. By 2026-10-19 it named 12 of the registry's
31 rows. The registry is the source of truth (process.md section 8); this block
is derived from it and must never be hand-edited. The curated notes elsewhere
on the page stay hand-written: they explain, the block enumerates.

The registry moved from CSV to TOML in the 2026-11-28 ai-template upgrade. An
interface row no longer lists the SRs it carries; each SR names the interfaces
it constrains, so the "Constrained by" column is read from the SR registry.

Same marker-splice contract as the kit's `gen_arch_map.py`: everything between
the markers is regenerated, everything outside them is left byte-for-byte, and
`--check` writes nothing and exits 1 when the block is stale, so the check
harness (`scripts/check.py`, step `if-index`) can gate on it.

Contract:
  Inputs:  --registry  the IF registry (default docs/requirements/interfaces.toml)
           --srs  the SR registry (default docs/requirements/system-requirements.toml)
           --doc  path to the page holding the marker pair (default docs/interfaces.md)
           --check  compare only; never write
  Outputs: the rewritten page (default mode), or a verdict line (--check)
  Exit:    0 up to date / rewritten; 1 stale under --check;
           2 markers missing, duplicated or out of order, or a registry has no rows
Stdlib only, Python 3.11+ (tomllib).
"""
import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = ROOT / "docs" / "requirements" / "interfaces.toml"
DEFAULT_SRS = ROOT / "docs" / "requirements" / "system-requirements.toml"
DEFAULT_DOC = ROOT / "docs" / "interfaces.md"

BEGIN = "<!-- BEGIN GENERATED IF INDEX -->"
END = "<!-- END GENERATED IF INDEX -->"

# The notes cell (which holds the old contract text) is often a paragraph; the
# index shows only its opening words, cut on a word boundary, so a row stays one
# readable line. The registry itself is where the full text is read.
SUMMARY_CHARS = 110

COLUMNS = ("IF", "Owner", "Far side", "Channel", "Status", "Version",
           "Constrained by", "Notes (opening words; full text in the registry)")


def id_number(if_id):
    """Numeric part of an `IF-###` id, for ordering; unparseable ids sort last."""
    match = re.fullmatch(r"IF-(\d+)", if_id.strip())
    return int(match.group(1)) if match else sys.maxsize


def cell(text):
    """Make a registry value safe inside one Markdown table cell.

    Collapses whitespace (a cell must be one line), escapes the pipe that would
    end the cell, and escapes `<` so a placeholder like `<path>` is shown
    rather than swallowed as an HTML tag.
    """
    text = " ".join((text or "").split())
    return text.replace("|", "\\|").replace("<", "&lt;")


def summary(contract):
    """The contract's opening words, at most SUMMARY_CHARS, cut on a space.

    An odd number of backticks would leave a code span open and swallow the
    rest of the row, so a cut that lands inside one backs up to before it.
    """
    text = " ".join((contract or "").split())
    if text.startswith("Contract: "):
        text = text[len("Contract: "):]
    if len(text) <= SUMMARY_CHARS:
        return text
    cut = text[:SUMMARY_CHARS]
    if " " in cut:
        cut = cut[:cut.rindex(" ")]
    if cut.count("`") % 2:
        cut = cut[:cut.rindex("`")].rstrip()
    return cut.rstrip(" ,;:(") + " …"


def names(values):
    """A list of ids or parties as one cell, `—` when empty."""
    parts = [str(v).strip() for v in values or [] if str(v).strip()]
    return ", ".join(parts) if parts else "—"


def far_side(row):
    """The row's far side, labelled with the direction its key states."""
    if row.get("consumers"):
        return "consumers: " + names(row["consumers"])
    if row.get("requestors"):
        return "requestors: " + names(row["requestors"])
    return "—"


def render(rows):
    """The Markdown table for `rows` (IF id -> row dict, plus `_srs`)."""
    lines = [
        "| " + " | ".join(COLUMNS) + " |",
        "|" + "|".join("---" for _ in COLUMNS) + "|",
    ]
    for if_id in sorted(rows, key=lambda i: (id_number(i), i)):
        row = rows[if_id]
        lines.append("| " + " | ".join([
            "**" + cell(if_id) + "**",
            cell(row.get("owner")),
            cell(far_side(row)),
            cell(row.get("channel")),
            cell(row.get("status")),
            cell(row.get("version")),
            cell(names(row.get("_srs"))),
            cell(summary(row.get("notes"))),
        ]) + " |")
    return "\n".join(lines)


def load_rows(registry_path, srs_path):
    """IF id -> row, each row carrying `_srs`: the SRs whose `constrains`
    names it. Raises ValueError when the IF registry has no rows."""
    with open(registry_path, "rb") as handle:
        rows = tomllib.load(handle).get("interface") or {}
    if not rows:
        raise ValueError("{} has no [interface.IF-###] rows".format(registry_path))
    with open(srs_path, "rb") as handle:
        srs = tomllib.load(handle).get("requirement") or {}
    for sr_id in sorted(srs, key=lambda i: (id_number(i.replace("SR-", "IF-")), i)):
        for if_id in srs[sr_id].get("constrains") or []:
            if if_id in rows:
                rows[if_id].setdefault("_srs", []).append(sr_id)
    return rows


def splice(doc_text, table):
    """`doc_text` with the region between the markers replaced by `table`.

    Raises ValueError unless exactly one BEGIN precedes exactly one END.
    """
    if doc_text.count(BEGIN) != 1 or doc_text.count(END) != 1:
        raise ValueError("expected exactly one {} and one {}".format(BEGIN, END))
    head, rest = doc_text.split(BEGIN)
    if END not in rest:
        raise ValueError("{} comes before {}".format(END, BEGIN))
    _, tail = rest.split(END)
    return head + BEGIN + "\n" + table + "\n" + END + tail


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--srs", type=Path, default=DEFAULT_SRS)
    parser.add_argument("--doc", type=Path, default=DEFAULT_DOC)
    parser.add_argument("--check", action="store_true",
                        help="do not write; exit 1 if the block is stale")
    args = parser.parse_args(argv)

    try:
        rows = load_rows(args.registry, args.srs)
        # newline="" keeps the page's own line endings exactly as they are.
        with open(args.doc, encoding="utf-8", newline="") as handle:
            current = handle.read()
        wanted = splice(current, render(rows))
    except ValueError as error:
        print("gen_if_index: ERROR - {}".format(error), file=sys.stderr)
        return 2

    if wanted == current:
        print("gen_if_index: OK - {} interface(s) indexed, block is current.".format(len(rows)))
        return 0
    if args.check:
        print("gen_if_index: STALE - {} does not match {}; run "
              "`python scripts/gen_if_index.py`.".format(args.doc, args.registry), file=sys.stderr)
        return 1
    with open(args.doc, "w", encoding="utf-8", newline="") as handle:
        handle.write(wanted)
    print("gen_if_index: WROTE - {} interface(s) indexed into {}.".format(len(rows), args.doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
