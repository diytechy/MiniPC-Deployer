"""One finance service at a time: none, Sure or Actual Budget (SR-099; LLR-1807,
LLR-1863; TC-2323, TC-2324, TC-2391, TC-2392).

WHY THIS EXISTS. The Owner, 2026-12-03: "the configuration should typically be
for a single finance service (None, Sure, or Actual Budget)". Actual had been
taken out of the stack on 2026-12-01; it comes back as one of three choices,
behind one knob, FINANCE_SERVICE, read by one helper
(stack/provision/finance-service.sh). Every step that touches Actual (the
compose profile, the bootstrap, the health check, the DNS record, the restore
default and the image bake) asks that helper, so no two of them can disagree.

  * TC-2323 reads the templates: Actual's service, site, tile and knobs exist,
    and its ledger volume is external, so no compose command can delete it.
  * TC-2324 reads the auditor's service: both ledgers are optional.
  * TC-2391 RUNS the helper against temporary .env files: the value table.
  * TC-2392 reads the scripts that act on the choice, and parses each.

Nothing here runs compose, docker or a container.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
COMPOSE = STACK / "docker-compose.yml"
CADDY = STACK / "caddy" / "Caddyfile"
ENVEX = STACK / ".env.example"
PROVISION = STACK / "provision"
HELPER = PROVISION / "finance-service.sh"
FIRSTBOOT = STACK / "autoinstall" / "firstboot.sh"
BAKE = ROOT / "vmtest" / "export-images.sh"

pytestmark = [pytest.mark.full, pytest.mark.smoke]


def compose():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def live(text):
    """Non-comment lines only: comments may name Actual to explain it."""
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def knobs():
    return dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", ENVEX.read_text(encoding="utf-8"), re.M))


def read(path):
    return path.read_text(encoding="utf-8")


# -- TC-2323: Actual is a choice, and its data cannot be deleted by compose ----

def test_tc2323_actual_runs_only_under_its_own_profile_llr1807():
    c = compose()
    actual = c["services"]["actual"]
    assert actual["image"] == "actualbudget/actual-server:${ACTUAL_IMAGE_TAG}"
    assert actual["profiles"] == ["actual"], "FINANCE_SERVICE owns this profile"
    assert actual["volumes"] == ["actual_data:/data"]
    assert set(actual["networks"]) == {"default", "admin"}
    assert "ACTUAL_HOST" not in c["services"]["caddy"]["environment"]


def test_tc2323_the_ledger_volume_is_external_and_the_cache_is_not_llr1807():
    vols = compose()["volumes"]
    assert vols["actual_data"] == {"external": True, "name": "${COMPOSE_PROJECT_NAME}_actual_data"}, \
        "external: `down -v` and a pruned config can never delete the budget"
    # The auditor's API cache is re-creatable and mounted on every box.
    assert not (vols.get("finance_actual_data") or {}).get("external")
    assert "finance_actual_data" in vols


def test_tc2323_the_site_is_gated_and_the_old_redirect_stays_gone_llr1807():
    caddy = live(read(CADDY))
    site = caddy.split("actual.admin.{$DOMAIN} {", 1)[1].split("\n}\n", 1)[0]
    assert "import protect_admin" in site and "reverse_proxy actual:5006" in site
    assert "{$ACTUAL_HOST}" not in caddy


def test_tc2323_the_portal_tile_says_it_is_a_choice_llr1807():
    services = yaml.safe_load(read(STACK / "homepage" / "services.yaml"))
    items = {name: cfg for group in services for entries in group.values()
             for item in entries for name, cfg in item.items()}
    assert items["Actual"]["href"] == "https://actual.admin.{{HOMEPAGE_VAR_DOMAIN}}/"
    assert "chosen finance service" in items["Actual"]["description"]


def test_tc2323_the_template_knobs_llr1807():
    k = knobs()
    assert k["FINANCE_SERVICE"] == "sure"
    assert k["SURE_ENABLED"] == "true", "sure needs Sure's own switch on (SR-100)"
    assert k["FINANCE_DATA_SOURCE"] == "sure"
    assert k["ACTUAL_PORT"] == "5006"
    assert k["FINANCE_ACTUAL_SYNC_ID"] == "" and k["FINANCE_ACTUAL_PASSWORD"] == ""
    assert "ACTUAL_SUBDOMAIN" not in k, "the old actual.<domain> redirect is gone"
    assert "actual" not in k["COMPOSE_PROFILES"].split(","), "the knob owns that profile"
    assert re.fullmatch(r"\d+\.\d+\.\d+", k["ACTUAL_IMAGE_TAG"])
    assert '--build-arg "ACTUAL_API_VERSION=${ACTUAL_IMAGE_TAG' in \
        read(ROOT / "scripts" / "ensure-local-images.sh")


def test_tc2323_the_bootstrap_and_the_helper_are_present_llr1807():
    # First boot calls both through `bash`, so neither needs its exec bit.
    assert (PROVISION / "provision-actual.sh").is_file()
    assert HELPER.is_file()
    assert 'bash "$STACK_DIR/provision/provision-actual.sh" --env' in read(FIRSTBOOT)


# -- TC-2324: the auditor waits for whichever ledger runs ----------------------

def test_tc2324_both_ledgers_optional_the_tracker_required_llr1807():
    fa = compose()["services"]["finance-auditor"]
    assert fa["depends_on"] == {
        "actual": {"condition": "service_healthy", "required": False},
        "sure-web": {"condition": "service_healthy", "required": False},
        "tracker": {"condition": "service_healthy"},
    }
    env = fa["environment"]
    assert env["ACTUAL_URL"] == "http://actual:5006"
    assert env["ACTUAL_SYNC_ID"] == "${FINANCE_ACTUAL_SYNC_ID:-}"
    assert env["ACTUAL_PASSWORD"] == "${FINANCE_ACTUAL_PASSWORD:-}"
    assert "finance_actual_data:/data/actual" in fa["volumes"]
    assert env["DATA_SOURCE"] == "${FINANCE_DATA_SOURCE:-sure}"


# -- TC-2391: the helper's value table, executed --------------------------------

def run(tmp_path, cmd, env_text, *args, environ=None):
    envfile = tmp_path / ".env"
    envfile.write_bytes(env_text.encode())
    e = {k: v for k, v in os.environ.items() if k != "COMPOSE_PROJECT_NAME"}
    e.update(environ or {})
    p = subprocess.run(["bash", str(HELPER), cmd, *args, "--env", str(envfile)],
                       capture_output=True, text=True, env=e, timeout=30)
    return p.returncode, p.stdout.strip(), p.stderr


@pytest.mark.parametrize("env_text,expect", [
    ("SURE_ENABLED=true\n", "unset"),                                   # predates the knob
    ("", "unset"),
    ("FINANCE_SERVICE=sure\nSURE_ENABLED=true\n", "sure"),
    ("FINANCE_SERVICE=\"actual\"\r\nSURE_ENABLED=false\r\n", "actual"),  # quoted, CRLF
    ("FINANCE_SERVICE=actual # the budget\nSURE_ENABLED=false\n", "actual"),
    ("FINANCE_SERVICE=none\nSURE_ENABLED=false\n", "none"),
    ("FINANCE_SERVICE=sure\nFINANCE_SERVICE=none\nSURE_ENABLED=false\n", "none"),  # last wins
])
def test_tc2391_choice_prints_the_value_llr1863(tmp_path, env_text, expect):
    rc, out, _ = run(tmp_path, "choice", env_text)
    assert (rc, out) == (0, expect)


@pytest.mark.parametrize("env_text", [
    "FINANCE_SERVICE=\n",
    "FINANCE_SERVICE=sure,actual\n",
    "FINANCE_SERVICE=both\n",
    "FINANCE_SERVICE=Actual\n",
])
def test_tc2391_anything_but_one_of_three_is_refused_llr1863(tmp_path, env_text):
    rc, out, err = run(tmp_path, "choice", env_text)
    assert rc == 2 and out == ""
    assert err.startswith("refused:") and "one finance service at a time" in err


@pytest.mark.parametrize("env_text", [
    "FINANCE_SERVICE=sure\n",
    "FINANCE_SERVICE=sure\nSURE_ENABLED=false\n",
    "FINANCE_SERVICE=sure\nSURE_ENABLED=\n",
    "FINANCE_SERVICE=none\n",
    "FINANCE_SERVICE=none\nSURE_ENABLED=true\n",
    "FINANCE_SERVICE=none\nSURE_ENABLED=\n",
    "FINANCE_SERVICE=actual\n",
    "FINANCE_SERVICE=actual\nSURE_ENABLED=true\n",
    "FINANCE_SERVICE=actual\nSURE_ENABLED=\n",
    "FINANCE_SERVICE=actual\nSURE_ENABLED=yes\n",
])
def test_tc2391_a_conflict_with_sure_enabled_is_refused_llr1863(tmp_path, env_text):
    rc, out, err = run(tmp_path, "choice", env_text)
    assert rc == 3 and out == "" and err.startswith("refused:")


def test_tc2391_notes_change_nothing_llr1863(tmp_path):
    rc, out, err = run(tmp_path, "choice",
                       "FINANCE_SERVICE=actual\nSURE_ENABLED=false\nFINANCE_DATA_SOURCE=sure\n")
    assert (rc, out) == (0, "actual")
    assert "FINANCE_DATA_SOURCE=sure does not match" in err


@pytest.mark.parametrize("env_text,profiles,expect", [
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=false\n", "ntfy,finance-auditor", "ntfy,finance-auditor,actual"),
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=false\n", "ntfy,actual", "ntfy,actual"),
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=false\n", "ntfy,sure,finance-auditor", "ntfy,finance-auditor,actual"),
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=false\n", "ntfy,*", "ntfy,actual"),
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=false\n", "", "actual"),
    ("FINANCE_SERVICE=sure\nSURE_ENABLED=true\n", "ntfy,actual,sure,*,finance-auditor", "ntfy,finance-auditor"),
    ("FINANCE_SERVICE=none\nSURE_ENABLED=false\n", "ntfy,actual,sure,*,finance-auditor", "ntfy"),
    ("SURE_ENABLED=true\n", "ntfy, actual, sure, *", "ntfy"),                  # unset: Actual, sure & * out of bulk up
    ("FINANCE_SERVICE=both\n", "finance-auditor,actual,sure,*", "finance-auditor"),  # refused: actual, sure & * out
])
def test_tc2391_profiles_follow_the_choice_llr1863(tmp_path, env_text, profiles, expect):
    rc, out, _ = run(tmp_path, "profiles", env_text, profiles)
    assert (rc, out) == (0, expect)


def test_tc2391_volume_name_follows_compose_project_naming_llr1863(tmp_path):
    assert run(tmp_path, "volume-name", "")[1] == "%s_actual_data" % tmp_path.name
    assert run(tmp_path, "volume-name", "COMPOSE_PROJECT_NAME=hub\n")[1] == "hub_actual_data"
    assert run(tmp_path, "volume-name", "COMPOSE_PROJECT_NAME=hub\n",
               environ={"COMPOSE_PROJECT_NAME": "envwins"})[1] == "envwins_actual_data"


def test_tc2391_the_shipped_template_chooses_sure_llr1863(tmp_path):
    p = subprocess.run(["bash", str(HELPER), "choice", "--env", str(ENVEX)],
                       capture_output=True, text=True, timeout=30)
    assert (p.returncode, p.stdout.strip(), p.stderr) == (0, "sure", "")


# -- TC-2392: every script reaches Actual only through the helper --------------

CHOICE_IS_ACTUAL = re.compile(r'finance-service\.sh"? choice[^\n]*\)"? = actual|"\$\{?_finance\}?" = actual|_finance:-\}" = actual')


@pytest.mark.parametrize("path", [FIRSTBOOT, PROVISION / "healthcheck.sh",
                                  PROVISION / "provision-technitium.sh",
                                  PROVISION / "restore-volumes.sh", BAKE, HELPER,
                                  PROVISION / "provision-actual.sh"])
def test_tc2392_every_script_parses_llr1863(path):
    assert subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode == 0, path


def test_tc2392_firstboot_applies_the_choice_and_bootstraps_only_actual_llr1863():
    fb = live(read(FIRSTBOOT))
    assert 'finance-service.sh" choice --env' in fb
    assert 'export COMPOSE_PROFILES=' in fb and 'finance-service.sh" profiles' in fb
    assert 'finance-service.sh" volume-name' in fb
    assert "com.docker.compose.volume=actual_data" in fb
    assert "stop actual" in fb
    assert not re.search(r"(compose[^\n]*\b(rm|down)\b[^\n]*actual|volume rm[^\n]*actual)", fb), \
        "Actual is stopped, never removed"
    # provision-actual.sh runs inside the `= actual` branch only.
    call = fb.index("provision-actual.sh")
    guard = fb.rfind('if [ "${_finance:-}" = actual ]', 0, call)
    assert guard != -1 and "fi" not in fb[guard:call].split()


def test_tc2392_healthcheck_dns_and_restore_act_only_for_actual_llr1863():
    hc = live(read(PROVISION / "healthcheck.sh"))
    assert 'finance-service.sh" choice' in hc and "= actual" in hc
    assert "ACTUAL_SUBDOMAIN" not in hc
    dns = live(read(PROVISION / "provision-technitium.sh"))
    assert re.search(r'finance-service\.sh" choice[^\n]*\)" = actual \]; then\n\s+add_a "\$TOKEN" "actual\.admin\.\$\{DOMAIN\}"', dns)
    rv = read(PROVISION / "restore-volumes.sh")
    table = re.search(r"^DEFAULT_TABLE='([^']*)'", rv, re.M).group(1)
    assert not [e for e in table.split() if e.startswith("actual:")], "appended only for actual"
    assert re.search(r'finance-service\.sh" choice[^\n]*\)" = actual', live(rv))
    assert 'finance-service.sh" volume-name' in live(rv)


def test_tc2392_the_bake_follows_the_knob_and_refuses_a_refusal_llr1863():
    bake = live(read(BAKE))
    assert 'finance-service.sh" choice --env "$ENV_FILE"' in bake
    assert 'if [ "$FINANCE_CHOICE" = actual ]; then\n    PROFILE_ARGS+=(--profile actual)' in bake
    assert 'die "FINANCE_SERVICE in $ENV_FILE is refused' in bake
    assert '[ "$p" != actual ] || continue' in bake


# -- Executed firstboot finance+Sure block (M1, M4) ----------------------------

def _px(path):
    text = Path(path).as_posix()
    if len(text) > 2 and text[1] == ":":
        text = "/" + text[0].lower() + text[2:]
    return text


def _finance_firstboot_block():
    text = read(FIRSTBOOT)
    start = text.find("# ── 4-pre-a2a.")
    if start == -1:
        start = text.index("# ── 4-pre-a2b. SURE")
    end = text.index("# ── 4-pre-a3.", start)
    return text[start:end]


def _run_firstboot_finance(tmp_path, env_text, *, sure_enabled=False, sure_state="inactive",
                           running_containers=()):
    """Execute firstboot's real finance + Sure blocks against stubbed systemctl and docker."""
    stack = tmp_path / "stack"
    (stack / "provision").mkdir(parents=True)
    (stack / "sure").mkdir(parents=True)
    shutil.copy(HELPER, stack / "provision" / HELPER.name)
    shutil.copy(PROVISION / "envfile.sh", stack / "provision" / "envfile.sh")
    shutil.copy(STACK / "sure" / "sure-unit.sh", stack / "sure" / "sure-unit.sh")
    shutil.copy(STACK / "sure" / "homehub-sure.service", stack / "sure" / "homehub-sure.service")
    (stack / ".env").write_bytes(env_text.encode("utf-8"))

    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    running = tmp_path / "running.txt"
    running.write_bytes(("\n".join(running_containers) + ("\n" if running_containers else "")).encode("utf-8"))
    volumes = tmp_path / "volumes.txt"
    volumes.write_text("", encoding="utf-8")

    docker_stub = tmp_path / "docker"
    docker_stub.write_bytes(r'''#!/usr/bin/env bash
printf 'docker %s\n' "$*" >> "$CALLS"
case "$1" in
    inspect)
        name="${!#}"
        if grep -qx -- "$name" "$RUNNING" 2>/dev/null; then
            echo true; exit 0
        fi
        echo false; exit 1 ;;
    volume)
        case "$2" in
            inspect)
                grep -qx -- "${!#}" "$VOLUMES" 2>/dev/null && exit 0
                exit 1 ;;
            create)
                printf '%s\n' "${!#}" >> "$VOLUMES"
                exit 0 ;;
        esac ;;
    compose)
        case " $* " in
            *" stop "*)
                for arg in "$@"; do
                    grep -vx -- "$arg" "$RUNNING" > "$RUNNING.new" || true
                    mv "$RUNNING.new" "$RUNNING"
                done
                exit 0 ;;
            *" up -d"*)
                printf 'BULK_UP_PROFILES=%s\n' "${COMPOSE_PROFILES-UNSET}" >> "$CALLS"
                IFS=, read -ra _up_p <<< "${COMPOSE_PROFILES:-}"
                for _p in "${_up_p[@]}"; do
                    case "$_p" in
                        '*') printf 'sure-postgres\nsure-redis\nsure-web\nsure-worker\nactual\n' >> "$RUNNING" ;;
                        sure) printf 'sure-postgres\nsure-redis\nsure-web\nsure-worker\n' >> "$RUNNING" ;;
                        actual) printf 'actual\n' >> "$RUNNING" ;;
                    esac
                done
                exit 0 ;;
        esac ;;
esac
exit 0
'''.encode("utf-8"))
    docker_stub.chmod(0o755)

    preamble = r'''set -euo pipefail
log() { echo "[firstboot] $*"; }
env_value() {
    local v
    [ -f "$STACK_DIR/.env" ] || return 0
    v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$STACK_DIR/.env" 2>/dev/null | tail -n1)"
    printf '%s' "${v%$'\r'}"
}
install() { echo "install $*" >> "$CALLS"; return 0; }
timeout() { echo "timeout $1" >> "$CALLS"; shift; "$@"; }
systemctl() {
    echo "systemctl $*" >> "$CALLS"
    case "$1" in
        is-enabled) [ -n "${STUB_SURE_ENABLED:-}" ] ;;
        is-active)
            echo "${STUB_SURE_STATE:-inactive}"
            case "${STUB_SURE_STATE:-inactive}" in active|reloading|refreshing) return 0 ;; *) return 3 ;; esac ;;
        show) echo; return 0 ;;
        stop) STUB_SURE_STATE=inactive; return 0 ;;
        *) return 0 ;;
    esac
}
'''
    script = tmp_path / "run.sh"
    script.write_bytes((
        preamble
        + 'export PATH="%s:$PATH"\n' % _px(tmp_path)
        + 'export DOCKER="%s"\n' % _px(docker_stub)
        + 'STACK_DIR="%s"\n' % _px(stack)
        + _finance_firstboot_block()
        + '\nprintf "PROFILES=%s\\n" "${COMPOSE_PROFILES:-}"\n'
        + 'echo BLOCK-DONE\n'
    ).encode("utf-8"))

    env = {k: v for k, v in os.environ.items() if k not in ("COMPOSE_PROFILES", "COMPOSE_PROJECT_NAME")}
    env.update(CALLS=_px(calls), RUNNING=_px(running), VOLUMES=_px(volumes), STUB_SURE_STATE=sure_state)
    if sure_enabled:
        env["STUB_SURE_ENABLED"] = "1"
    proc = subprocess.run(["bash", _px(script)], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and "BLOCK-DONE" in proc.stdout, proc.stdout + proc.stderr
    rem_running = [l for l in running.read_text(encoding="utf-8").splitlines() if l]
    call_lines = [l for l in calls.read_text(encoding="utf-8").splitlines() if l]
    return proc, call_lines, rem_running


def test_tc2392_firstboot_legacy_unset_preserves_running_actual_llr1863(tmp_path):
    """M1: a legacy .env without FINANCE_SERVICE leaves a running Actual container untouched."""
    proc, calls, running = _run_firstboot_finance(
        tmp_path, "COMPOSE_PROFILES=ntfy\n", running_containers=["actual"])
    assert "actual" in running, "legacy unset must not stop a running Actual container"
    assert not any("stop actual" in c for c in calls), calls
    assert "left as it is" in proc.stdout


@pytest.mark.parametrize("env_text", [
    "FINANCE_SERVICE=sure\nSURE_ENABLED=true\n",
    "FINANCE_SERVICE=none\nSURE_ENABLED=false\n",
])
def test_tc2392_firstboot_explicit_non_actual_stops_running_actual_llr1863(tmp_path, env_text):
    """M1: explicit sure or none stops a running Actual container (never removes it)."""
    _, calls, running = _run_firstboot_finance(
        tmp_path, env_text, running_containers=["actual"])
    assert "actual" not in running
    assert any("compose --profile actual stop actual" in c for c in calls), calls


@pytest.mark.parametrize("env_text,sure_enabled,running_in", [
    ("FINANCE_SERVICE=actual\nSURE_ENABLED=true\n", False, ["actual"]),
    ("FINANCE_SERVICE=both\nSURE_ENABLED=true\n", False, ["actual"]),
    ("FINANCE_SERVICE=sure\n", True, ["sure-web", "sure-postgres", "actual"]),
    ("FINANCE_SERVICE=actual\n", True, ["sure-web", "sure-postgres"]),
])
def test_tc2392_firstboot_refusal_changes_neither_sure_nor_actual_llr1863(
        tmp_path, env_text, sure_enabled, running_in):
    """M4: a refused or conflicting config must not enable, start, disable or stop Sure or Actual."""
    _, calls, running = _run_firstboot_finance(
        tmp_path, env_text, sure_enabled=sure_enabled,
        sure_state="active" if sure_enabled else "inactive",
        running_containers=running_in)
    assert sorted(running) == sorted(running_in), calls
    assert not any(c.startswith("systemctl enable homehub-sure") for c in calls), calls
    assert not any(c.startswith("systemctl start ") and "homehub-sure" in c for c in calls), calls
    assert not any(c.startswith("systemctl disable homehub-sure") for c in calls), calls
    assert not any(c.startswith("systemctl stop homehub-sure") for c in calls), calls
    assert not any("stop actual" in c for c in calls), calls
    assert not any("volume create" in c for c in calls), calls


@pytest.mark.parametrize("sure_enabled", [True, False])
def test_tc2392_firstboot_transition_from_running_sure_to_actual_stops_sure_llr1863(
        tmp_path, sure_enabled):
    """M4: switching from a running Sure (unit-managed or legacy) to actual stops Sure and enables Actual."""
    sure_containers = ["sure-postgres", "sure-redis", "sure-web", "sure-worker"]
    proc, calls, running = _run_firstboot_finance(
        tmp_path,
        "FINANCE_SERVICE=actual\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,finance-auditor\n",
        sure_enabled=sure_enabled,
        sure_state="active" if sure_enabled else "inactive",
        running_containers=sure_containers,
    )
    assert running == [], (proc.stdout, calls)
    assert any("compose --profile sure stop" in c for c in calls), calls
    assert any("volume create" in c and "actual_data" in c for c in calls), calls
    assert "PROFILES=ntfy,finance-auditor,actual" in proc.stdout


@pytest.mark.parametrize("sure_enabled", [True, False])
def test_tc2392_firstboot_transition_from_running_sure_to_none_stops_sure_llr1863(
        tmp_path, sure_enabled):
    """M4: switching from a running Sure (unit-managed or legacy) to none leaves zero ledgers running."""
    sure_containers = ["sure-postgres", "sure-redis", "sure-web", "sure-worker"]
    proc, calls, running = _run_firstboot_finance(
        tmp_path,
        "FINANCE_SERVICE=none\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,finance-auditor\n",
        sure_enabled=sure_enabled,
        sure_state="active" if sure_enabled else "inactive",
        running_containers=sure_containers,
    )
    assert running == [], (proc.stdout, calls)
    assert any("compose --profile sure stop" in c for c in calls), calls
    assert "PROFILES=ntfy" in proc.stdout


@pytest.mark.parametrize("env_text,expect_profiles,expect_running", [
    (
        "FINANCE_SERVICE=actual\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,sure,finance-auditor\n",
        "ntfy,finance-auditor,actual",
        ["actual"],
    ),
    (
        "FINANCE_SERVICE=none\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,sure,finance-auditor\n",
        "ntfy",
        [],
    ),
    (
        "FINANCE_SERVICE=actual\nSURE_ENABLED=true\nCOMPOSE_PROFILES=ntfy,sure\n",
        "ntfy",
        [],
    ),
    (
        "FINANCE_SERVICE=both\nSURE_ENABLED=true\nCOMPOSE_PROFILES=sure\n",
        "",
        [],
    ),
    (
        "FINANCE_SERVICE=none\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,*\n",
        "ntfy",
        [],
    ),
    (
        "FINANCE_SERVICE=actual\nSURE_ENABLED=false\nCOMPOSE_PROFILES=ntfy,*\n",
        "ntfy,actual",
        ["actual"],
    ),
    (
        "FINANCE_SERVICE=sure\nSURE_ENABLED=true\nCOMPOSE_PROFILES=ntfy,*\n",
        "ntfy",
        [],
    ),
    (
        "FINANCE_SERVICE=both\nSURE_ENABLED=true\nCOMPOSE_PROFILES=*\n",
        "",
        [],
    ),
])
def test_tc2392_bulk_compose_up_never_starts_sure_from_legacy_profile_llr1863(
        tmp_path, env_text, expect_profiles, expect_running):
    """C4: legacy COMPOSE_PROFILES naming sure is stripped before bulk docker compose up -d."""
    sure_containers = ["sure-postgres", "sure-redis", "sure-web", "sure-worker"]
    # Run the real firstboot finance+Sure block and then firstboot's bulk `docker compose up -d`.
    stack = tmp_path / "stack"
    (stack / "provision").mkdir(parents=True)
    (stack / "sure").mkdir(parents=True)
    shutil.copy(HELPER, stack / "provision" / HELPER.name)
    shutil.copy(PROVISION / "envfile.sh", stack / "provision" / "envfile.sh")
    shutil.copy(STACK / "sure" / "sure-unit.sh", stack / "sure" / "sure-unit.sh")
    shutil.copy(STACK / "sure" / "homehub-sure.service", stack / "sure" / "homehub-sure.service")
    (stack / ".env").write_bytes(env_text.encode("utf-8"))

    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    running = tmp_path / "running.txt"
    initial = sure_containers if "SURE_ENABLED=false" in env_text else []
    running.write_bytes(("\n".join(initial) + ("\n" if initial else "")).encode("utf-8"))
    volumes = tmp_path / "volumes.txt"
    volumes.write_text("", encoding="utf-8")

    docker_stub = tmp_path / "docker"
    docker_stub.write_bytes(r'''#!/usr/bin/env bash
printf 'docker %s\n' "$*" >> "$CALLS"
case "$1" in
    inspect)
        name="${!#}"
        if grep -qx -- "$name" "$RUNNING" 2>/dev/null; then echo true; exit 0; fi
        echo false; exit 1 ;;
    volume)
        case "$2" in
            inspect) grep -qx -- "${!#}" "$VOLUMES" 2>/dev/null && exit 0; exit 1 ;;
            create) printf '%s\n' "${!#}" >> "$VOLUMES"; exit 0 ;;
        esac ;;
    compose)
        case " $* " in
            *" stop "*)
                for arg in "$@"; do
                    grep -vx -- "$arg" "$RUNNING" > "$RUNNING.new" || true
                    mv "$RUNNING.new" "$RUNNING"
                done
                exit 0 ;;
            *" up -d"*)
                printf 'BULK_UP_PROFILES=%s\n' "${COMPOSE_PROFILES-UNSET}" >> "$CALLS"
                IFS=, read -ra _up_p <<< "${COMPOSE_PROFILES:-}"
                for _p in "${_up_p[@]}"; do
                    case "$_p" in
                        '*') printf 'sure-postgres\nsure-redis\nsure-web\nsure-worker\nactual\n' >> "$RUNNING" ;;
                        sure) printf 'sure-postgres\nsure-redis\nsure-web\nsure-worker\n' >> "$RUNNING" ;;
                        actual) printf 'actual\n' >> "$RUNNING" ;;
                    esac
                done
                exit 0 ;;
        esac ;;
esac
exit 0
'''.encode("utf-8"))
    docker_stub.chmod(0o755)

    # Pull firstboot's exact bulk compose up line so the test tracks firstboot.sh.
    fb_text = read(FIRSTBOOT)
    assert "\ndocker compose up -d || _compose_rc=$?\n" in fb_text
    preamble = r'''set -euo pipefail
log() { echo "[firstboot] $*"; }
env_value() {
    local v
    [ -f "$STACK_DIR/.env" ] || return 0
    v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$STACK_DIR/.env" 2>/dev/null | tail -n1)"
    printf '%s' "${v%$'\r'}"
}
install() { echo "install $*" >> "$CALLS"; return 0; }
timeout() { echo "timeout $1" >> "$CALLS"; shift; "$@"; }
systemctl() {
    echo "systemctl $*" >> "$CALLS"
    case "$1" in
        is-enabled) [ -n "${STUB_SURE_ENABLED:-}" ] ;;
        is-active) echo "inactive"; return 3 ;;
        show) echo; return 0 ;;
        *) return 0 ;;
    esac
}
'''
    script = tmp_path / "run_bulk.sh"
    script.write_bytes((
        preamble
        + 'export PATH="%s:$PATH"\n' % _px(tmp_path)
        + 'export DOCKER="%s"\n' % _px(docker_stub)
        + 'STACK_DIR="%s"\n' % _px(stack)
        + _finance_firstboot_block()
        + '\n_compose_rc=0\ndocker compose up -d || _compose_rc=$?\necho BLOCK-DONE\n'
    ).encode("utf-8"))

    env = {k: v for k, v in os.environ.items() if k not in ("COMPOSE_PROFILES", "COMPOSE_PROJECT_NAME")}
    env.update(CALLS=_px(calls), RUNNING=_px(running), VOLUMES=_px(volumes))
    proc = subprocess.run(["bash", _px(script)], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and "BLOCK-DONE" in proc.stdout, proc.stdout + proc.stderr
    call_lines = calls.read_text(encoding="utf-8").splitlines()
    assert f"BULK_UP_PROFILES={expect_profiles}" in call_lines, call_lines
    rem = sorted(l for l in running.read_text(encoding="utf-8").splitlines() if l)
    assert rem == sorted(expect_running), (rem, call_lines)
