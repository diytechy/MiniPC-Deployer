"""The macgames site on the hub: three classic-Mac games as OtterTube home add-ons (SR-179, SR-180).

What runs here, on the dev PC: the compose mount and the knob's resolution, the
Caddy block (read from the file: the fixed name, the headers, the exact routes,
no encode, no browse), the DNS record's knob reading (the real lines of
provision-technitium.sh run under bash with a stub add_a), the template's
default, and the privacy rules for the Owner's disk images (nothing but the
README is trackable, the ISO and the stack delivery are made with `git archive`,
nothing backs the folder up).

What does not: Caddy actually serving the routes - the real block in the hub's
Caddy image, stack/macgames/tests/macgames-lab.sh (TC-1877).
Implements: TC-1870..TC-1876.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
SITE = STACK / "macgames" / "site"
# The dev PC's built bundle, when it is there: read, never copied.
PAYLOAD = Path(os.environ.get("MACGAMES_PAYLOAD") or r"D:\SystemlessBuild\ottertube-link\site")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def caddyfile() -> str:
    return read(STACK / "caddy" / "Caddyfile")


def caddy_block() -> str:
    text = caddyfile()
    block = text[text.index("\nmacgames.{$DOMAIN} {\n") + 1:]
    return block[:block.index("\n}\n") + 3]


def handle_body(block: str, matcher: str) -> str:
    """The body of `handle <matcher> { ... }` (one level of braces)."""
    start = block.index("handle %s {" % matcher)
    depth, i = 0, block.index("{", start)
    for j in range(i, len(block)):
        if block[j] == "{":
            depth += 1
        elif block[j] == "}":
            depth -= 1
            if depth == 0:
                return block[i + 1:j]
    raise AssertionError("unbalanced handle " + matcher)


def compose():
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(read(STACK / "docker-compose.yml"))


def env_example() -> list[tuple[str, str]]:
    out = []
    for line in read(STACK / ".env.example").splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line)
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def git_or_skip() -> str:
    git = shutil.which("git")
    if not git or not (ROOT / ".git").exists():
        pytest.skip("needs git and a checkout")
    return git


# ── TC-1870 the folder, mounted read-only into caddy and nowhere else ────────


def test_tc1870_caddy_mounts_the_site_folder_read_only_and_nothing_else_does():
    doc = compose()
    assert "./macgames/site:/srv/macgames:ro" in doc["services"]["caddy"]["volumes"]
    for name, svc in doc["services"].items():
        if name != "caddy":
            assert "macgames" not in json.dumps(svc.get("volumes", [])), name
    readme = SITE / "README.md"
    assert readme.is_file()
    text = read(readme)
    assert "MACGAMES_SITE_ENABLED" in text and "never replace" in text.lower()
    assert "Owner's personal" in text


# ── TC-1871 the block: fixed name, gate, headers, no encode, no browse ───────


def test_tc1871_the_block_has_a_fixed_name_the_lan_gate_and_the_bundles_headers():
    block = caddy_block()
    assert block.startswith("macgames.{$DOMAIN} {\n"), "a literal name under DOMAIN, no host variable"
    assert "MACGAMES_HOST" not in caddyfile() and "MACGAMES_SUBDOMAIN" not in read(STACK / "docker-compose.yml")
    assert "MACGAMES_SUBDOMAIN" not in read(STACK / ".env.example").replace("no subdomain knob", "")
    assert "    import acme_cloudflare\n" in block
    assert "    @lan remote_ip {$LAN_CIDR}\n" in block
    assert block.rstrip().endswith('    handle {\n        respond "macgames: LAN only" 403\n    }\n}')
    lan = handle_body(block, "@lan")
    assert 'header Content-Security-Policy "frame-ancestors https://ottertube.{$DOMAIN} https://ot-prev.{$DOMAIN}"' in lan
    assert "header Cross-Origin-Opener-Policy same-origin" in lan
    assert "header Cross-Origin-Embedder-Policy credentialless" in lan
    assert "header X-Content-Type-Options nosniff" in lan
    assert "root * /srv/macgames" in lan
    code = "\n".join(l for l in block.splitlines() if not l.lstrip().startswith("#"))
    assert not re.search(r"^\s*(encode|browse|reverse_proxy|basic_auth|basicauth|forward_auth)\b", code, re.M)
    assert not re.search(r"file_server\s+(\S+\s+)?browse", code)
    assert "*." not in code and "wildcard" not in code
    # the env list at the top of the file names the new variable
    assert "{env.MACGAMES_SITE_ENABLED}" in caddyfile().split("macgames.{$DOMAIN} {")[0]


@pytest.mark.skipif(not (PAYLOAD / "ottertube-link.json").exists(), reason="needs the dev PC's built bundle (MACGAMES_PAYLOAD)")
def test_tc1871_the_csp_is_the_bundles_frame_ancestors_with_the_domain_abstracted():
    link = json.loads(read(PAYLOAD / "ottertube-link.json"))
    hosts = link["hosts"]
    assert len(hosts) == 2
    domain = hosts[0].split("://ottertube.", 1)[1]
    assert hosts == ["https://ottertube." + domain, "https://ot-prev." + domain]
    abstract = link["frame_ancestors"].replace(domain, "{$DOMAIN}")
    assert 'header Content-Security-Policy "%s"' % abstract in handle_body(caddy_block(), "@lan")
    # the bundle's _headers asks for exactly the two isolation headers the block sends
    headers = read(PAYLOAD / "_headers")
    assert "Cross-Origin-Opener-Policy: same-origin" in headers
    assert "Cross-Origin-Embedder-Policy: credentialless" in headers


# ── TC-1872 the routes: the list, the one page, the README refused ───────────


def test_tc1872_the_list_is_exact_the_games_are_one_page_and_the_readme_is_refused():
    block = caddy_block()
    lan = handle_body(block, "@lan")
    assert "@mg_list path /index.json /index.json.sig\n" in lan
    body = handle_body(lan, "@mg_list")
    assert 'header >Cache-Control "no-cache"' in body and "file_server" in body
    assert "rewrite" not in body and "encode" not in body
    assert "@mg_game path /clockwerx /clockwerx/ /delirium /delirium/ /blobbo /blobbo/\n" in lan
    body = handle_body(lan, "@mg_game")
    assert 'header >Cache-Control "no-cache"' in body
    assert "rewrite * /index.html" in body and "file_server" in body
    assert handle_body(lan, "@mg_readme").strip() == "respond 404"
    assert "@mg_readme path /README.md\n" in lan
    # the catch-all is the last handle in the LAN branch, and the README refusal
    # precedes it (named matchers keep their written order)
    assert lan.rstrip().endswith("handle {\n            file_server\n        }")
    assert lan.index("handle @mg_readme {") < lan.rindex("        handle {\n")
    assert lan.index("handle @mg_list {") < lan.index("handle @mg_game {") < lan.index("handle @mg_readme {")


# ── TC-1873 the knob turns the whole block into 404, first, at request time ──


def test_tc1873_the_site_knob_turns_the_block_into_404_before_anything_else():
    block = caddy_block()
    gate = '@mg_site_off expression `{env.MACGAMES_SITE_ENABLED} != "true"`\n'
    assert gate in block
    assert handle_body(block, "@mg_site_off").strip() == 'respond "macgames: site off" 404'
    first_handle = re.search(r"^    handle\b.*$", block, re.M).group(0)
    assert first_handle == "    handle @mg_site_off {"
    assert block.index("handle @mg_site_off {") < block.index("handle @lan {")
    assert "{$MACGAMES_SITE_ENABLED}" not in caddyfile(), "never substituted at parse time"


# ── TC-1874 compose and the template: absent is off ──────────────────────────


def test_tc1874_compose_hands_caddy_the_knob_defaulting_off_and_the_template_ships_it_off():
    env = compose()["services"]["caddy"]["environment"]
    assert env["MACGAMES_SITE_ENABLED"] == "${MACGAMES_SITE_ENABLED:-false}"
    assert not any(k.startswith("MACGAMES_") and k != "MACGAMES_SITE_ENABLED" for k in env)
    pairs = env_example()
    keys = [k for k, _ in pairs]
    assert keys.count("MACGAMES_SITE_ENABLED") == 1
    assert dict(pairs)["MACGAMES_SITE_ENABLED"] == "false"
    assert not [k for k in keys if k.startswith("MACGAMES_") and k != "MACGAMES_SITE_ENABLED"]


# ── TC-1875 the DNS record follows the knob (the real lines, under bash) ─────


def dns_lines() -> str:
    text = read(STACK / "provision" / "provision-technitium.sh")
    start = text.index('    if [ "${MACGAMES_SITE_ENABLED:-}" = true ]; then')
    end = text.index("    fi\n", start) + len("    fi\n")
    return text[start:end]


@pytest.mark.parametrize("value, record", [
    ("true", True),
    ("false", False),
    ("True", False),    # exactly `true`, as the Caddyfile reads it
    ("TRUE", False),
    ("yes", False),
    ("1", False),
    ("", False),
    (" true", False),
    (None, False),      # a .env that predates the knob
])
def test_tc1875_the_record_exists_exactly_while_the_knob_is_true(value, record):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("needs bash")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MACGAMES_", "OTTERTUBE_"))}
    env.update({"DOMAIN": "home.example", "LAN_IP": "192.0.2.5", "TOKEN": "t"})
    if value is not None:
        env["MACGAMES_SITE_ENABLED"] = value
    script = "set -euo pipefail\nadd_a() { echo \"A $2 $3\"; }\nf() {\n%s}\nf\n" % dns_lines()
    out = subprocess.run([bash, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert (out.stdout.strip() == "A macgames.home.example 192.0.2.5") is record, out.stdout
    assert "*." not in dns_lines()


def test_tc1875_the_name_is_not_a_knob_in_provisioning_and_the_script_parses():
    tech = read(STACK / "provision" / "provision-technitium.sh")
    assert "MACGAMES_SUBDOMAIN" not in tech
    assert tech.count("macgames.${DOMAIN}") == 1
    bash = shutil.which("bash")
    if bash:
        assert subprocess.run([bash, "-n", str(STACK / "provision" / "provision-technitium.sh")]).returncode == 0


# ── TC-1876 the Owner's disk images never leave the dev PC and the hub ───────


def test_tc1876_only_the_readme_is_trackable_in_the_site_folder():
    git = git_or_skip()

    def ignored(rel):
        return subprocess.run([git, "check-ignore", "-q", rel], cwd=ROOT).returncode == 0
    for rel in ("private/clockwerx.img", "private/delirium.img", "index.json", "index.html", "macgames-site-4a9c606b.tgz",
                ".hidden", "private/.hidden", "a/b/c/d.bin", "README.txt"):
        assert ignored("stack/macgames/site/" + rel), rel
    assert not ignored("stack/macgames/site/README.md")
    tracked = subprocess.run([git, "ls-files", "stack/macgames"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert not [t for t in tracked if t.startswith("stack/macgames/site/") and t != "stack/macgames/site/README.md"], tracked


def test_tc1876_the_iso_and_the_stack_delivery_carry_tracked_files_only_and_nothing_backs_the_folder_up():
    # the ISO payload: `git archive HEAD`, never the worktree (an ignored payload on a dev checkout is not baked)
    common = read(ROOT / "vmtest" / "lib" / "common.sh")
    body = common[common.index("copy_repo_into_payload() {"):]
    body = body[:body.index("\n}\n")]
    assert 'archive --format=tar HEAD' in body
    # the whole-worktree fallback (a non-git export, or no git) copies ignored files too, so it must leave the
    # payload folder out by name: a payload unpacked into such a tree would otherwise be baked (Sol, 2026-11-19)
    assert body.index("archive --format=tar HEAD") < body.index("WHOLE-WORKTREE")
    fallback = body[body.index("WHOLE-WORKTREE"):]
    assert "--exclude=./stack/macgames/site" in fallback[:fallback.index("tar -x")]
    # the stack delivery to a running hub: also `git archive`
    assert '"archive", "--format=tar", revision, "stack"' in read(ROOT / "scripts" / "deploy_stack.py")
    # the image export is docker images only
    export = read(ROOT / "vmtest" / "export-images.sh")
    assert "docker save" in export and "macgames" not in export
    # no tooling that builds an image or takes a backup names the folder
    for path in (list((ROOT / "vmtest").rglob("*.sh")) + list((STACK / "backup").glob("*.sh")) + [STACK / "autoinstall" / "firstboot.sh"]):
        text = read(path)
        if path.name == "common.sh" and path.parent.name == "lib":
            # the one permitted mention: the fallback's exclusion of the folder, and the log line naming it
            text = text.replace("--exclude=./stack/macgames/site", "")
            text = "\n".join(l for l in text.splitlines() if not ("log " in l and "stack/macgames/site is left out" in l))
        assert "stack/macgames" not in text and "/srv/macgames" not in text, path
    # backup sets are named volumes and one path under /var/lib; none is under the stack folder
    for rel in ("stack/macgames", "macgames"):
        assert rel not in "\n".join(l for l in read(STACK / ".env.example").splitlines() if "BACKUP" in l)
