"""Immich reads one photo tree, read-only, as an External Library (LLR-1570).

HomeHub ruled (A17(i), 2026-08-30) that Immich reads the household's photo
library read-only and is not a photo store, and its open item C49 asks the
Owner to register that tree in Immich's UI. Until this mount existed the
container held only Immich's own upload store, so C49's first step could not
pass. What is asserted here is that the SHIPPED compose and template still
carry that shape, because each part is one plausible edit away from harm:

- `:ro` dropped, and Immich's trash or "delete from disk" reaches originals;
- the default pointed at ${MEDIA_ROOT}/immich, and an empty knob offers Immich
  its own thumbnails and encoded videos as a library to import;
- the knob missing from .env.example, and the deploy template can never set it
  (HomeHub's Materialize-Deploy fills only keys the template carries);
- the upload store made read-only by a careless copy, and Immich stops.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
COMPOSE = STACK / "docker-compose.yml"
ENVEX = STACK / ".env.example"

pytestmark = pytest.mark.smoke

KNOB = "IMMICH_EXTERNAL_LIBRARY_DIR"
LIBRARY_TARGET = "/external/library"


@pytest.fixture(scope="module")
def immich_volumes():
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return compose["services"]["immich-server"]["volumes"]


def _split_volume(volume):
    """Short-syntax `source:target[:mode]` -> parts, ignoring colons inside ${...}.

    A plain split breaks on `${KNOB:-default}`, whose `:-` is interpolation.
    """
    parts, current, depth = [], "", 0
    for char in volume:
        if char == "{" and current.endswith("$"):
            depth += 1
        elif char == "}" and depth:
            depth -= 1
        if char == ":" and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += char
    parts.append(current)
    return parts


def _volume_for(volumes, target):
    """The (source, target, mode) of the one short-syntax mount at `target`."""
    matches = [_split_volume(v) for v in volumes if _split_volume(v)[1] == target]
    assert len(matches) == 1, f"expected one mount at {target}, got {matches}"
    source, _, *mode = matches[0]
    return source, target, (mode[0] if mode else "rw")


def test_library_is_mounted_read_only_from_the_knob_tc1820(immich_volumes):
    source, _, mode = _volume_for(immich_volumes, LIBRARY_TARGET)
    assert mode == "ro"
    assert source == "${IMMICH_EXTERNAL_LIBRARY_DIR:-${MEDIA_ROOT}/photos}"


def test_default_is_never_immichs_own_store_tc1820(immich_volumes):
    source, _, _ = _volume_for(immich_volumes, LIBRARY_TARGET)
    default = re.fullmatch(r"\$\{" + KNOB + r":-(.+)\}", source).group(1)
    store, _, _ = _volume_for(immich_volumes, "/data")
    assert store == "${MEDIA_ROOT}/immich"
    assert default != store and not default.startswith(store + "/")
    # ...nor a tree that CONTAINS the store: Jellyfin's ${MEDIA_ROOT} default
    # would hand Immich its own thumbnails one directory down.
    assert not store.startswith(default.rstrip("/") + "/")


def test_upload_store_stays_writable_tc1820(immich_volumes):
    _, _, mode = _volume_for(immich_volumes, "/data")
    assert mode == "rw"


def test_knob_is_in_the_template_exactly_once_and_empty_tc1820():
    template = ENVEX.read_text(encoding="utf-8")
    assert re.findall(rf"(?m)^{KNOB}=(.*)$", template) == [""]


# ── TC-2389: why a reimage cannot bring back the 2026-08 restart loop ─────────
#
# Immich v3.4.1's StorageService.onBootstrap (server/src/services/
# storage.service.ts) keeps a per-folder "checked" flag in its database
# (system_metadata, key SystemFlags.mountChecks). With no flag it calls
# createMountFile, which makes the folder (recursively) and writes `.immich`
# into it, empty or absent alike; with the flag set it only verifies, and a
# missing `.immich` is an ImmichStartupError, which is the loop HomeHub WI-072
# recorded. So the loop needs a database that survived with an emptied or
# unmounted store. These assert the premise that a reimage gives Immich a fresh
# database: immich_db is a named Docker volume, the installer's layout rebuilds
# the system disk (and with it /var/lib/docker), and restore-volumes does not
# bring the database back. They cannot show what a live hub does on its next
# reimage.

USER_DATA = STACK / "autoinstall" / "user-data"
RESTORE = STACK / "provision" / "restore-volumes.sh"
FIRSTBOOT = STACK / "autoinstall" / "firstboot.sh"


def _code(path):
    return "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))


def test_immichs_database_is_a_named_volume_on_the_system_disk_tc2389():
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert "immich_db:/var/lib/postgresql/data" in compose["services"]["immich-db"]["volumes"]
    # Declared with no driver or options: a plain local volume under
    # /var/lib/docker, not a bind onto a data drive that outlives a reimage.
    assert compose["volumes"]["immich_db"] is None


def test_a_reimage_rebuilds_the_system_disk_tc2389():
    storage = yaml.safe_load(USER_DATA.read_text(encoding="utf-8"))["autoinstall"]["storage"]
    assert storage["layout"]["name"] == "lvm"
    assert "config" not in storage, "an explicit layout could preserve /var/lib/docker"


def test_restore_volumes_does_not_bring_the_database_back_tc2389():
    table = re.search(r"^DEFAULT_TABLE='([^']*)'", RESTORE.read_text(encoding="utf-8"), re.M)
    assert table, "restore-volumes.sh's DEFAULT_TABLE moved; update this test"
    entries = table.group(1).split()
    assert entries, "the table parsed empty"
    for entry in entries:
        assert "immich" not in entry, entry


def test_provisioning_writes_no_immich_marker_tc2389():
    # A marker written by provisioning would defeat Immich's guard on a store
    # that has really gone missing (WI-072's brief, point 4).
    for path in [FIRSTBOOT, *sorted((STACK / "provision").glob("*.sh"))]:
        assert ".immich" not in _code(path), path
