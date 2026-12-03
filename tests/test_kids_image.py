"""The kids kiosk's install-image partition, as the seeds declare it.

Verifies: TC-2383.

Three seeds install the kiosk, and each must agree about the disk:
  * the pinned seed (stack/autoinstall/kids/user-data) makes four partitions,
    the third an ext4 labelled kids-image mounted at /var/lib/kids-image;
  * the reinstall seed (vmtest/lib/kids_reinstall_seed.py) keeps that partition
    and its filesystem, wipes and remakes the other three, and is otherwise the
    same install;
  * the confirm seed (build-repacked-iso.sh's awk) drops the disk pin, which
    three editors find by indentation (`match:` at six spaces, the selector at
    eight), so the explicit layout must keep that shape.
What these cannot show: that curtin honours `preserve` on this geometry, that
the mini-PC boots UEFI, or that casper finds the ISO by iso-scan. Those need
the lab (HomeHub WI-310's done-when).
"""

from __future__ import annotations

import copy
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
USER_DATA = REPO / "stack" / "autoinstall" / "kids" / "user-data"
SEED_GEN = REPO / "vmtest" / "lib" / "kids_reinstall_seed.py"
BUILDER = REPO / "vmtest" / "build-repacked-iso.sh"

sys.path.insert(0, str(SEED_GEN.parent))
import kids_reinstall_seed  # noqa: E402


def _pinned():
    return yaml.safe_load(USER_DATA.read_text(encoding="utf-8"))


def _by_type(config, kind):
    return [a for a in config if a.get("type") == kind]


def test_pinned_seed_declares_the_image_partition_tc2383():
    config = _pinned()["autoinstall"]["storage"]["config"]
    parts = {a["id"]: a for a in _by_type(config, "partition")}
    assert [p["number"] for p in parts.values()] == [1, 2, 3, 4]
    fmt = [a for a in _by_type(config, "format") if a.get("label") == "kids-image"]
    assert len(fmt) == 1 and fmt[0]["fstype"] == "ext4"
    assert parts[fmt[0]["volume"]]["number"] == 3
    mounts = {a["path"]: a for a in _by_type(config, "mount")}
    assert mounts["/var/lib/kids-image"]["device"] == fmt[0]["id"]
    assert set(mounts) == {"/", "/boot", "/boot/efi", "/var/lib/kids-image"}
    disk = _by_type(config, "disk")[0]
    assert disk["ptable"] == "gpt" and disk["match"] == {"model": "FPT310M8SSD128G"}


def test_disk_selector_keeps_the_indentation_its_editors_rely_on_tc2383():
    text = USER_DATA.read_text(encoding="utf-8")
    block = text[text.index("\n  storage:\n"):]
    block = block[: re.search(r"\n  [a-z_-]+:", block[1:]).start() + 1]
    assert re.search(r"^      match:\s*$", block, re.M)
    assert re.search(r"^        model: FPT310M8SSD128G$", block, re.M)


def test_reinstall_seed_preserves_only_the_image_tc2383():
    seed = kids_reinstall_seed.build(_pinned())
    config = seed["autoinstall"]["storage"]["config"]
    disk = _by_type(config, "disk")[0]
    assert disk["preserve"] is True and "wipe" not in disk
    image_fmt = [a for a in _by_type(config, "format") if a.get("label") == "kids-image"][0]
    for part in _by_type(config, "partition"):
        assert part["preserve"] is True
        if part["id"] == image_fmt["volume"]:
            assert "wipe" not in part
        else:
            assert part["wipe"] == "superblock"
    for fmt in _by_type(config, "format"):
        assert fmt["preserve"] is (fmt is image_fmt)
    # Same disk pin, same mounts.
    assert disk["match"] == _by_type(_pinned()["autoinstall"]["storage"]["config"], "disk")[0]["match"]
    assert {a["path"] for a in _by_type(config, "mount")} == {"/", "/boot", "/boot/efi", "/var/lib/kids-image"}


def test_reinstall_seed_is_otherwise_the_same_install_tc2383(tmp_path):
    out = tmp_path / "user-data"
    subprocess.run([sys.executable, str(SEED_GEN), str(USER_DATA), str(out)], check=True)
    assert out.read_text(encoding="utf-8").startswith("#cloud-config\n")
    a, b = _pinned(), yaml.safe_load(out.read_text(encoding="utf-8"))
    a["autoinstall"].pop("storage"); b["autoinstall"].pop("storage")
    assert a == b


@pytest.mark.parametrize("break_it, reason", [
    (lambda d: d["autoinstall"]["storage"].update(config=None, layout={"name": "lvm"}), "explicit config"),
    (lambda d: [a.pop("label", None) for a in d["autoinstall"]["storage"]["config"]], "labelled kids-image"),
    (lambda d: d["autoinstall"].update({"interactive-sections": ["storage"]}), "unattended"),
])
def test_reinstall_seed_refuses_a_shape_it_cannot_preserve_tc2383(break_it, reason, capsys):
    doc = copy.deepcopy(_pinned())
    break_it(doc)
    with pytest.raises(SystemExit):
        kids_reinstall_seed.build(doc)
    assert reason in capsys.readouterr().err


def test_confirm_seed_awk_still_drops_the_pin_tc2383():
    src = BUILDER.read_text(encoding="utf-8")
    prog = re.search(r"\nawk '\n(  /\^  storage:/.*?)\n' \"\$NOCLOUD_DIR/user-data\"", src, re.S)
    assert prog, "build-repacked-iso.sh's confirm-seed awk moved; update this test"
    res = subprocess.run(["awk", prog.group(1)], input=USER_DATA.read_text(encoding="utf-8"),
                         capture_output=True, text=True, check=True)
    confirm = yaml.safe_load(res.stdout)
    disk = _by_type(confirm["autoinstall"]["storage"]["config"], "disk")[0]
    assert "match" not in disk
    assert disk["ptable"] == "gpt"  # only the selector went
    assert confirm["autoinstall"]["interactive-sections"] == ["storage"]


def _load_verifier():
    import importlib.util
    path = REPO / "stack" / "autoinstall" / "kids" / "kids-image-verify.py"
    spec = importlib.util.spec_from_file_location("kids_image_verify", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dump_seed(doc):
    return "#cloud-config\n" + yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=4096)


def test_verifier_and_xorriso_are_shipped_in_kids_image_tc2381():
    pkgs = [
        line.split("#", 1)[0].strip()
        for line in (REPO / "stack" / "autoinstall" / "kids" / "packages.list").read_text(encoding="utf-8").splitlines()
    ]
    assert "xorriso" in pkgs
    assert "python3-yaml" in pkgs
    ud = USER_DATA.read_text(encoding="utf-8")
    assert "kids-image-verify.py /target/usr/local/sbin/kids-image-verify" in ud
    assert "/usr/local/sbin/kids-image-verify" in ud
    assert "/usr/bin/xorriso" in ud


def test_verifier_accepts_generated_reinstall_seed_tc2381():
    verifier = _load_verifier()
    seed = kids_reinstall_seed.build(_pinned())
    verifier.verify_reinstall_seed_text(_dump_seed(seed), expected_hostname="kids-kiosk", expected_part_number=3)


@pytest.mark.parametrize("mutate,fragment", [
    (lambda d: d["autoinstall"].update({"interactive-sections": ["storage"]}), "unattended"),
    (lambda d: d["autoinstall"]["identity"].update({"username": "hubops"}), "kids kiosk"),
    (lambda d: _by_type(d["autoinstall"]["storage"]["config"], "disk")[0].update({"preserve": False}), "disk does not have preserve"),
    (lambda d: _by_type(d["autoinstall"]["storage"]["config"], "disk")[0].update({"wipe": "superblock"}), "disk carries a wipe"),
    (lambda d: [a.update({"preserve": False}) for a in d["autoinstall"]["storage"]["config"] if a.get("label") == "kids-image"], "kids-image format does not have preserve"),
    (lambda d: [a.update({"wipe": "superblock"}) for a in d["autoinstall"]["storage"]["config"] if a.get("id") == "part-image"], "kids-image partition carries a wipe"),
    (lambda d: [a.update({"preserve": False}) for a in d["autoinstall"]["storage"]["config"] if a.get("id") == "part-root"], "partition 'part-root' does not have preserve"),
    (lambda d: d["autoinstall"]["storage"]["config"].append(
        {"type": "format", "id": "fmt-reformat-image", "volume": "part-image", "fstype": "ext4", "preserve": False}
    ), "more than one format"),
    (lambda d: d["autoinstall"]["storage"]["config"].append(
        {"type": "lvm_volgroup", "id": "vg0", "name": "vg0", "devices": ["part-image"]}
    ), "unsupported storage action type"),
    (lambda d: d["autoinstall"]["storage"].update({"layout": {"name": "lvm"}}), "unexpected storage keys"),
])
def test_verifier_rejects_unsafe_reinstall_seed_tc2381(mutate, fragment):
    verifier = _load_verifier()
    seed = copy.deepcopy(kids_reinstall_seed.build(_pinned()))
    mutate(seed)
    with pytest.raises(ValueError, match=fragment):
        verifier.verify_reinstall_seed_text(_dump_seed(seed), expected_hostname="kids-kiosk", expected_part_number=3)


def test_verifier_rejects_mismatched_partition_number_tc2381():
    verifier = _load_verifier()
    seed = kids_reinstall_seed.build(_pinned())
    with pytest.raises(ValueError, match="partition number"):
        verifier.verify_reinstall_seed_text(_dump_seed(seed), expected_hostname="kids-kiosk", expected_part_number=4)


def test_verifier_rejects_missing_cloud_config_header_tc2381():
    verifier = _load_verifier()
    seed = kids_reinstall_seed.build(_pinned())
    raw = yaml.safe_dump(seed, sort_keys=False, default_flow_style=False, width=4096)
    with pytest.raises(ValueError, match="#cloud-config"):
        verifier.verify_reinstall_seed_text(raw, expected_hostname="kids-kiosk", expected_part_number=3)


def _build_test_iso(
    tmp_path,
    name,
    user_data_text,
    *,
    meta_data_text="instance-id: kids-kiosk-001\nlocal-hostname: kids-kiosk\n",
    with_meta=True,
    with_vmlinuz=True,
    with_initrd=True,
):
    import shutil
    if not shutil.which("xorriso"):
        pytest.skip("xorriso not installed")
    root = tmp_path / (name + "_root")
    (root / "nocloud-reinstall").mkdir(parents=True)
    (root / "nocloud-reinstall" / "user-data").write_text(user_data_text, encoding="utf-8")
    if with_meta:
        (root / "nocloud-reinstall" / "meta-data").write_text(meta_data_text, encoding="utf-8")
    if with_vmlinuz or with_initrd:
        (root / "casper").mkdir(parents=True)
    if with_vmlinuz:
        (root / "casper" / "vmlinuz").write_bytes(b"fake-kernel-bytes")
    if with_initrd:
        (root / "casper" / "initrd").write_bytes(b"fake-initrd-bytes")
    iso = tmp_path / (name + ".iso")
    subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-R", "-o", str(iso), str(root)], check=True)
    return iso


def test_verifier_cli_accepts_packaged_prod_and_sim_isos_and_requires_boot_files_tc2381(tmp_path):
    """C2 + C3: verify packaged ISO artifacts (prod and real vmtest/lib/kids.sh SIM) and require boot/NoCloud files."""
    import shutil
    verifier_script = REPO / "stack" / "autoinstall" / "kids" / "kids-image-verify.py"
    prod_seed = _dump_seed(kids_reinstall_seed.build(_pinned()))
    prod_iso = _build_test_iso(tmp_path, "prod", prod_seed)

    res = subprocess.run(
        [sys.executable, str(verifier_script), str(prod_iso),
         "--expected-hostname", "kids-kiosk", "--expected-part-number", "3"],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr

    # Missing boot files or NoCloud meta-data must be refused.
    for kw, desc in [
        ({"with_vmlinuz": False}, "missing vmlinuz"),
        ({"with_initrd": False}, "missing initrd"),
        ({"with_meta": False}, "missing meta-data"),
        ({"meta_data_text": "instance-id: kids-kiosk-001\nlocal-hostname: wrong-host\n"}, "mismatched meta-data host"),
    ]:
        bad_iso = _build_test_iso(tmp_path, desc.replace(" ", "_"), prod_seed, **kw)
        bad_res = subprocess.run(
            [sys.executable, str(verifier_script), str(bad_iso),
             "--expected-hostname", "kids-kiosk", "--expected-part-number", "3"],
            capture_output=True, text=True,
        )
        assert bad_res.returncode == 2, f"{desc} should fail: {bad_res.stderr}"

    # Render the REAL SIM user-data + meta-data via vmtest/lib/kids.sh render_kids_seed_tree
    # (stubbing copy_repo_into_payload so it does not copy the whole repository).
    if not shutil.which("bash") or not shutil.which("openssl"):
        pytest.skip("bash/openssl required for real vmtest/lib/kids.sh SIM render")
    sim_out = tmp_path / "sim_build"
    sim_out.mkdir()
    render_cmd = (
        f'set -euo pipefail; '
        f'. "{REPO}/vmtest/lib/common.sh"; '
        f'. "{REPO}/vmtest/lib/kids.sh"; '
        f'copy_repo_into_payload() {{ mkdir -p "$2"; }}; '
        f'render_kids_seed_tree "{REPO}" "{sim_out}" test-kids-image'
    )
    subprocess.run(["bash", "-c", render_cmd], check=True, capture_output=True, text=True)
    sim_reinstall = tmp_path / "sim-reinstall-user-data"
    subprocess.run(
        [sys.executable, str(SEED_GEN), str(sim_out / "iso-root" / "user-data"), str(sim_reinstall)],
        check=True,
    )
    sim_meta = (sim_out / "iso-root" / "meta-data").read_text(encoding="utf-8")
    sim_iso = _build_test_iso(
        tmp_path, "sim", sim_reinstall.read_text(encoding="utf-8"), meta_data_text=sim_meta
    )

    sim_ok = subprocess.run(
        [sys.executable, str(verifier_script), str(sim_iso),
         "--expected-hostname", "kids-kiosk-vmtest", "--expected-part-number", "3"],
        capture_output=True, text=True,
    )
    assert sim_ok.returncode == 0, sim_ok.stderr

    # Cross-target mismatch: SIM ISO refused on production host and vice versa.
    sim_on_prod = subprocess.run(
        [sys.executable, str(verifier_script), str(sim_iso),
         "--expected-hostname", "kids-kiosk", "--expected-part-number", "3"],
        capture_output=True, text=True,
    )
    assert sim_on_prod.returncode == 2
