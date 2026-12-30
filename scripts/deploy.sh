#!/usr/bin/env bash
set -euo pipefail
umask 077

APP_DIR=${APP_DIR:-$HOME/ai-gateway}
BRANCH=${BRANCH:-main}
HEALTH_URL=${HEALTH_URL:-http://127.0.0.1:8000/health/ready}
STARTUP_WAIT_SECONDS=${STARTUP_WAIT_SECONDS:-5}
HEALTHCHECK_TIMEOUT_SECONDS=${HEALTHCHECK_TIMEOUT_SECONDS:-30}
HEALTHCHECK_INTERVAL_SECONDS=${HEALTHCHECK_INTERVAL_SECONDS:-1}
export PATH="$HOME/.local/bin:$PATH"
export UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_BUILDS=1
export UV_PYTHON_DOWNLOADS=never

SERVICE=ai-gateway
MAIN_EXE_HELPER=/usr/local/sbin/ai-gateway-main-exe
APP_PYTHON_VERSION=3.14.11
APP_PYTHON_BUILD=20261215
APP_PYTHON_SHA256=cc9a7e89fa9f3b807638b25f6bee0ca227136f26f5ee1c96a9af385c091fc4c9
APP_LIBPYTHON_SHA256=b3238a8a55ff99dba17ed8d4fddcadb631dd1c1403de96a38b3812ef0855d525
APP_PYTHON=${APP_PYTHON:-$HOME/.local/share/ai-gateway/cpython-$APP_PYTHON_VERSION+$APP_PYTHON_BUILD/bin/python3.14}
SYSTEMD_DIR=/etc/systemd/system/ai-gateway.service.d
DROPIN="$SYSTEMD_DIR/10-deploy-runtime-env.conf"
RUNTIME_ENV=.deploy-runtime.env
LAST_DEPLOY=.last_deploy_commit

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

[[ ${SERVICE_NAME:-$SERVICE} == "$SERVICE" ]] || die "Only $SERVICE may be deployed"
stage_only=false
case $# in
  0) ;;
  1) [[ $1 == --stage-only ]] || die "Usage: deploy.sh [--stage-only | --rollback RELEASE]"
     stage_only=true ;;
  2) [[ $1 == --rollback && $2 =~ ^[0-9a-f]{40,64}\.[[:alnum:]]+$ ]] ||
       die "Usage: deploy.sh [--stage-only | --rollback RELEASE]" ;;
  *) die "Usage: deploy.sh [--stage-only | --rollback RELEASE]" ;;
esac
commands=(git flock tar timeout sha256sum realpath)
if ! "$stage_only"; then commands+=(curl sudo systemctl python3.11 id stat); fi
for command in "${commands[@]}"; do
  command -v "$command" >/dev/null || die "Required command missing: $command"
done
for duration in "$STARTUP_WAIT_SECONDS" "$HEALTHCHECK_TIMEOUT_SECONDS" "$HEALTHCHECK_INTERVAL_SECONDS"; do
  [[ $duration =~ ^(0|[1-9][0-9]{0,3})$ ]] || die "Invalid health check timing: $duration"
done
(( HEALTHCHECK_TIMEOUT_SECONDS > 0 && HEALTHCHECK_INTERVAL_SECONDS > 0 )) ||
  die "Health check timeout and interval must be positive"

cd -- "${APP_DIR/#\~/$HOME}" || die "APP_DIR is inaccessible: $APP_DIR"
APP_DIR=$(pwd -P)
[[ $(git rev-parse --show-toplevel) == "$APP_DIR" ]] || die "APP_DIR must be the repository root"
# systemd expands percent specifiers in EnvironmentFile paths.
[[ $APP_DIR != *[$'\r\n\t%\\\"']* ]] || die "APP_DIR contains unsupported characters"
STATE="$APP_DIR/.deploy"
PENDING="$STATE/pending"
for path in "$STATE" "$STATE/releases" "$STATE/resolved" "$STATE/lock"; do
  [[ ! -L $path ]] || die "Deployment state cannot be a symlink: $path"
done
mkdir -p -- "$STATE/releases" "$STATE/resolved"
exec 9>>"$STATE/lock"
flock -n 9 || die "Another deployment or rollback holds $STATE/lock"

BASE_URL=${HEALTH_URL%/}
BASE_URL=${BASE_URL%/*}
BASE_URL=${BASE_URL%/health}
LIVE_URL="$BASE_URL/health/live"
VERSION_URL="$BASE_URL/version"

clean_tree() {
  local status files
  status=$(git status --porcelain=v1 --untracked-files=no --ignore-submodules=none) &&
    [[ -z $status ]] &&
    files=$(git ls-files -v) &&
    [[ ! $files =~ (^|$'\n')[Sa-z]" " ]]
}

sudo_run() { LC_ALL=C sudo -n -k -u root -- "$@" </dev/null; }
service() { sudo_run systemctl "$1" "$SERVICE"; }
request() {
  local response
  response=$(curl --fail --silent --show-error --max-time "$1" --write-out $'\n%{http_code}' -- "$2") ||
    return 1
  [[ ${response##*$'\n'} == 200 ]] || return 1
  printf '%s\n' "${response%$'\n'*}"
}

check_version() {
  # /version exposes seven characters of commit_sha and the full app_version.
  python3.11 -I -c '
import json
import sys

def version(payload):
    return tuple(payload[key] for key in ("app_version", "commit_sha"))

try:
    actual = version(json.load(sys.stdin))
    if not all(isinstance(value, str) and value for value in actual):
        raise ValueError("missing version metadata")
    if sys.argv[1] == "expected":
        expected = tuple(sys.argv[2:])
    elif sys.argv[1] == "previous":
        with open(sys.argv[2]) as snapshot:
            expected = version(json.load(snapshot))
    elif sys.argv[1] == "baseline":
        if actual[0] == "unavailable" or actual[1] != sys.argv[2]:
            raise ValueError("no usable version metadata for the previous checkout")
        expected = actual
    elif sys.argv[1] == "shape":
        expected = actual
    else:
        raise ValueError("unknown version check")
    if actual != expected:
        raise ValueError(f"expected version {expected!r}, found {actual!r}")
except (KeyError, TypeError, ValueError) as exc:
    sys.exit(f"/version verification failed: {exc}")
' "$@"
}

check_process_executable() {
  local pid expected actual
  if "$use_main_exe_helper"; then
    expected=$(stat -Lc '%d:%i' -- "$APP_PYTHON") &&
      actual=$(sudo_run "$MAIN_EXE_HELPER") && [[ $actual == "$expected" ]]
  else
    pid=$(systemctl show -p MainPID --value "$SERVICE") && [[ $pid =~ ^[1-9][0-9]*$ ]] &&
      [[ /proc/$pid/exe -ef $APP_PYTHON ]]
  fi
}

probe() {
  local deadline=$1 url remaining
  shift
  service is-active >/dev/null || return 1
  if [[ $1 == expected ]]; then
    check_process_executable || return 1
  fi
  for url in "$LIVE_URL" "$HEALTH_URL" "$VERSION_URL"; do
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || return 1
    if [[ $url == "$VERSION_URL" ]]; then
      request "$remaining" "$url" | check_version "$@" || return 1
    else
      request "$remaining" "$url" >/dev/null || return 1
    fi
  done
}

wait_for_release() {
  sleep "$STARTUP_WAIT_SECONDS" || return 1
  local deadline=$((SECONDS + HEALTHCHECK_TIMEOUT_SECONDS)) remaining
  until probe "$deadline" "$@"; do
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || return 1
    sleep "$((remaining < HEALTHCHECK_INTERVAL_SECONDS ? remaining : HEALTHCHECK_INTERVAL_SECONDS))" || return 1
  done
}

present() { [[ -e $1 || -L $1 ]]; }

check_new_paths() {
  # Even ignored files must survive. Check new paths before the service stops.
  git diff --no-renames --name-only --diff-filter=A -z "$1" "$2" -- |
    while IFS= read -r -d '' path; do
      if present "$path"; then
        log "Target checkout would overwrite local path: $path" >&2
        return 1
      fi
      while [[ $path == */* ]]; do
        path=${path%/*}
        if [[ -L $path || ( -e $path && ! -d $path ) ]]; then
          log "Target checkout would overwrite local path: $path" >&2
          return 1
        fi
      done
    done
}

write_dropin() {
  sudo_run mkdir -p -- "$SYSTEMD_DIR" &&
    sudo_run install -m 0644 -- "$1" "$DROPIN"
}

require_sudo() {
  # This script is streamed over SSH, so keep the read-only policy check inline.
  python3.11 -I - "$@" <<'PYTHON' || die "Noninteractive sudo authorization could not be proved for: $*"
import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys


def listing(*options):
    result = subprocess.run(
        ["sudo", "-n", "-k", "-ll", *options],
        stdin=subprocess.DEVNULL, capture_output=True,
        env={**os.environ, "LC_ALL": "C"}, timeout=5,
    )
    if result.returncode or result.stderr:
        raise ValueError
    return result.stdout.decode("utf-8").strip("\n")


def rule(block):
    fields, separator, commands = block.partition("\n    Commands:\n")
    if not separator or not commands or any(not line.startswith("\t") for line in commands.split("\n")):
        raise ValueError
    parsed = {}
    for line in fields.split("\n"):
        key, separator, value = line.removeprefix("    ").partition(": ")
        if not line.startswith("    ") or not separator or key in parsed:
            raise ValueError
        parsed[key] = value
    return parsed, [line[1:] for line in commands.split("\n")]


def passwordless(fields):
    options = fields.get("Options", "").split(", ")
    return options.count("!authenticate") == 1 and "authenticate" not in options


def matches(spec, executable, arguments):
    # For Bookworm, recognize literal executable paths and simple argument globs.
    # Unknown expressions can affect precedence and must never be assumed absent.
    path, _, pattern = spec.removeprefix("!").partition(" ")
    if path == "ALL" and not pattern:
        return True
    if not re.fullmatch(r"/[a-zA-Z0-9_./+@-]+", path) or path.endswith("/"):
        return None
    if os.path.basename(path) != os.path.basename(executable):
        return False
    if path != executable:
        try:
            if not os.path.samefile(path, executable):
                return False
        except OSError:
            return None
    if not pattern:
        return True
    if pattern == '""':
        return not arguments
    if pattern.startswith("^") or set(pattern) & set("[]\\"):
        return None
    if not pattern.isascii() or not arguments.isascii():
        return None
    return fnmatch.fnmatchcase(arguments, pattern)


def legacy_passwordless(executable, arguments):
    # The local sudoers file backend lists its applicable rules in policy order.
    # Other backends can use different precedence, and scoped Defaults can
    # change command resolution between listing and execution.
    nss = Path("/etc/nsswitch.conf").read_text()
    sources = re.findall(r"^\s*sudoers\s*:\s*([^#\n]*)", nss, re.M)
    if sources and [source.split() for source in sources] != [["files"]]:
        return False
    policy = listing()
    header = re.search(r"^User [^\n]+ may run the following commands on [^\n]+:\n", policy, re.M)
    entries = "\nSudoers entry:\n"
    if not header:
        return False
    defaults = policy[:header.start()]
    if "Runas and Command-specific defaults" in defaults or "runchroot=" in defaults:
        return False
    blocks = policy[header.end():].split(entries)
    if blocks[0] or len(blocks) < 2:
        return False
    for block in reversed(blocks[1:]):
        fields, commands = rule(block.strip("\n"))
        if fields.keys() - {"RunAsUsers", "RunAsGroups", "Options"}:
            return False
        for spec in reversed(commands):
            match = matches(spec, executable, arguments)
            if match is False:
                continue
            if match is None:
                return False
            users = fields.get("RunAsUsers", "").split(", ")
            groups = fields.get("RunAsGroups", "ALL").split(", ")
            if not set(users) <= {"root", "#0", "ALL"} or not set(groups) <= {"root", "#0", "ALL"}:
                return False
            return not spec.startswith("!") and passwordless(fields)
    return False


def authorized(command):
    output = listing("-u", "root", "--", *command)
    arguments = " ".join(command[1:])
    header, _, body = output.partition("\n")
    if header.startswith("Sudoers entry:"):
        block, separator, matched = body.partition("\n    Matched: ")
        if not separator:
            return False
        fields, _ = rule(block)
        if fields.keys() & {"NotBefore", "NotAfter", "Chroot"}:
            return False
    else:
        matched = output
        fields = None

    executable, _, listed_arguments = matched.partition(" ")
    requested = command[0]
    verified_executable = executable if requested.startswith("/") else os.path.basename(executable)
    if ("\n" in matched or not executable.startswith("/")
            or verified_executable != requested or listed_arguments != arguments):
        return False
    if fields is not None:
        return passwordless(fields)

    # Debian Bookworm (sudo 1.9.13p3) prints only the permitted command, even
    # with -ll. A successful listing alone says nothing about its PASSWD tag.
    return legacy_passwordless(executable, arguments)


try:
    permitted = authorized(sys.argv[1:])
except (OSError, ValueError, subprocess.SubprocessError):
    permitted = False
sys.exit(0 if permitted else 1)
PYTHON
}

preflight_process_executable() {
  local deploy_uid service_user service_uid
  deploy_uid=$(id -u) || die "Cannot determine deploy UID"
  [[ $deploy_uid != 0 ]] || return 0
  service_user=$(systemctl show -p User --value "$SERVICE") || die "Cannot determine $SERVICE user"
  service_uid=$(id -u -- "${service_user:-root}") || die "Cannot determine $SERVICE UID"
  if [[ $service_uid != "$deploy_uid" ]]; then
    [[ -f $MAIN_EXE_HELPER && -x $MAIN_EXE_HELPER ]] ||
      die "Cross-UID process verification requires $MAIN_EXE_HELPER"
    require_sudo "$MAIN_EXE_HELPER"
    use_main_exe_helper=true
  fi
}

preflight_sudo() {
  local action
  remove_dropin=false
  for action in stop start is-active; do
    require_sudo systemctl "$action" "$SERVICE"
  done
  require_sudo systemctl daemon-reload
  if present "$previous/dropin"; then
    require_sudo cp -a --remove-destination -- "$previous/dropin" "$DROPIN"
  elif [[ $1 == deploy ]] || present "$DROPIN"; then
    require_sudo rm -- "$DROPIN"
    remove_dropin=true
  fi
  if [[ $1 == deploy ]] && ! cmp -s -- "$release/dropin" "$DROPIN"; then
    require_sudo mkdir -p -- "$SYSTEMD_DIR"
    require_sudo install -m 0644 -- "$release/dropin" "$DROPIN"
    update_dropin=true
  fi
}

restore_file() {
  local snapshot=$1 destination=$2
  if present "$snapshot"; then
    rm -f -- "$release/restore-file" &&
      cp -a -- "$snapshot" "$release/restore-file" &&
      mv -Tf -- "$release/restore-file" "$destination"
  else
    rm -f -- "$destination"
  fi
}

restore_checkout() {
  local sha branch
  sha=$(cat "$previous/head") || return 1
  branch=$(cat "$previous/branch") || return 1
  clean_tree || return 1
  if [[ -n $branch ]]; then
    [[ $(git rev-parse --verify "refs/heads/$branch") == "$sha" ]] || return 1
    git checkout --no-overwrite-ignore "$branch" || return 1
  else
    git checkout --detach --no-overwrite-ignore "$sha" || return 1
  fi
  [[ $(git rev-parse HEAD) == "$sha" ]]
}

rollback() {
  local version_check=(shape)
  local restored_commit
  log "Restoring previous release from $previous"
  clean_tree || return 1
  service stop || return 1
  restore_checkout || return 1
  if present "$previous/venv"; then
    # A renamed physical venv is usable again once restored to its original path.
    if present .venv; then
      [[ -L .venv && $(readlink .venv) == "$release/venv" ]] || return 1
      rm -- .venv || return 1
    fi
    mv -T -- "$previous/venv" .venv || return 1
  fi
  [[ -x .venv/bin/python ]] || return 1
  restore_file "$previous/runtime-env" "$RUNTIME_ENV" || return 1
  restore_file "$previous/last-deploy" "$LAST_DEPLOY" || return 1
  if present "$previous/dropin"; then
    sudo_run cp -a --remove-destination -- "$previous/dropin" "$DROPIN" || return 1
  elif present "$DROPIN"; then
    "$remove_dropin" && sudo_run rm -- "$DROPIN" || return 1
  fi
  restored_commit=$(git rev-parse HEAD) || return 1
  if [[ -f $previous/version.json ]] &&
     check_version baseline "${restored_commit:0:7}" < "$previous/version.json"; then
    version_check=(previous "$previous/version.json")
  fi
  sudo_run systemctl daemon-reload &&
    service start &&
    wait_for_release "${version_check[@]}" &&
    rm -- "$PENDING" || return 1
  [[ ${version_check[0]} == previous ]] || return 3
}

report_rollback() {
  local result=0
  rollback || result=$?
  case $result in
    0) log "Previous release restored and verified" ;;
    3)
      log "WARNING: Previous checkout and environment restored and service is healthy. Rollback version unverified because no usable previous /version response was recorded." >&2
      return 3
      ;;
    *)
      log "ERROR: rollback failed. Recovery required for ${release##*/}. Pending journal: $PENDING" >&2
      return 2
      ;;
  esac
}

finish() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ -L $PENDING && $(readlink "$PENDING") == "$release" ]]; then
    log "Deployment interrupted or verification failed"
    report_rollback || exit "$?"
    exit 1
  fi
  exit "$status"
}

if [[ ${1:-} == --rollback ]]; then
  release="$STATE/releases/$2"
  previous="$release/previous"
  [[ -f $previous/head && -f $previous/branch ]] || die "No recovery snapshot for $2"
  if present "$PENDING"; then
    [[ -L $PENDING && $(readlink "$PENDING") == "$release" ]] || die "Different release has pending recovery"
  else
    [[ -f $release/verified && -L .venv && $(readlink .venv) == "$release/venv" &&
       $(git rev-parse HEAD) == "${2%%.*}" ]] || die "Release $2 is not the current verified deployment"
  fi
  clean_tree || die "Tracked working tree is dirty"
  preflight_sudo rollback
  if ! present "$PENDING"; then
    ln -s -- "$release" "$PENDING"
  fi
  report_rollback
  exit 0
fi

! present "$PENDING" || die "A deployment needs recovery: $(readlink "$PENDING")"
clean_tree || die "Tracked working tree is dirty or has hidden index entries"
command -v uv >/dev/null || die "uv is required (install it at ~/.local/bin/uv or put it on PATH)"
if ! "$stage_only"; then
  [[ -x .venv/bin/python ]] || die "A recoverable existing .venv is required"
  [[ ${APP_DEPENDENCIES_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || die "Set APP_DEPENDENCIES_SHA256 to the approved resolution digest from staging"
fi
git check-ref-format "refs/heads/$BRANCH" || die "Invalid deployment branch: $BRANCH"

current=$(git rev-parse HEAD)
target_ref=refs/ai-gateway/deploy-target
git fetch --no-tags --no-write-fetch-head --refmap= origin "+refs/heads/$BRANCH:$target_ref"
target=$(git rev-parse --verify "$target_ref^{commit}")
if [[ ${COMMIT_SHA:-} != "$target" ]]; then
  die "Expected COMMIT_SHA=${COMMIT_SHA:-<unset>} but origin/$BRANCH resolved to $target"
fi
version="$BRANCH-${target:0:12}"
[[ $(git show "$target:.python-version") == "$APP_PYTHON_VERSION" ]] ||
  die "Target $target does not require CPython $APP_PYTHON_VERSION"

for revision in "$current" "$target"; do
  reserved=$(git ls-tree --name-only "$revision" -- .env data .venv .deploy "$RUNTIME_ENV" "$LAST_DEPLOY")
  [[ -z $reserved ]] || die "Revision $revision tracks reserved runtime paths: $reserved"
done
check_new_paths "$current" "$target" || die "Unsafe target checkout"

runtime_env() { printf 'APP_VERSION=%s\nCOMMIT_SHA=%s\n' "$version" "$target"; }
runtime_dropin() { printf '[Service]\nEnvironmentFile=%s/%s\n' "$APP_DIR" "$RUNTIME_ENV"; }
freeze() { uv --no-config pip freeze --python "$1"; }
check_dependencies() { uv --no-config pip check --python "$1"; }
digest() { sha256sum < "$1" | cut -d ' ' -f 1; }

runtime_identity() {
  timeout 10s env -i PATH=/usr/bin:/bin "$1" -I - <<'PYTHON'
import os
import platform
import sqlite3
import sys
import sysconfig

print(sys.implementation.name, platform.python_version(), sys.version_info.releaselevel)
print(platform.system(), platform.machine(), sysconfig.get_config_var("SOABI"))
print(int(bool(sysconfig.get_config_var("Py_GIL_DISABLED"))), int(sys._is_gil_enabled()))
print(os.confstr("CS_GNU_LIBC_VERSION"))
print(f"SQLite {sqlite3.sqlite_version}")
print(os.path.realpath(sys.base_prefix))
PYTHON
}

[[ $APP_PYTHON == /* && -f $APP_PYTHON && -x $APP_PYTHON ]] ||
  die "APP_PYTHON must name the provisioned CPython $APP_PYTHON_VERSION executable"
APP_PYTHON=$(realpath -e -- "$APP_PYTHON")
runtime_root=${APP_PYTHON%/bin/python3.14}
[[ $runtime_root != "$APP_PYTHON" && $runtime_root != *[$'\n\r']* &&
   $(digest "$APP_PYTHON") == "$APP_PYTHON_SHA256" &&
   -f $runtime_root/lib/libpython3.14.so.1.0 &&
   $(digest "$runtime_root/lib/libpython3.14.so.1.0") == "$APP_LIBPYTHON_SHA256" ]] ||
  die "APP_PYTHON does not match the approved CPython $APP_PYTHON_VERSION build $APP_PYTHON_BUILD"
runtime=$(runtime_identity "$APP_PYTHON") || die "Cannot inspect APP_PYTHON"
mapfile -t runtime_fields <<< "$runtime"
[[ ${#runtime_fields[@]} == 6 &&
   ${runtime_fields[0]} == "cpython $APP_PYTHON_VERSION final" &&
   ${runtime_fields[1]} == 'Linux aarch64 cpython-314-aarch64-linux-gnu' &&
   ${runtime_fields[2]} == '0 1' &&
   ${runtime_fields[3]} =~ ^glibc\ 2\.([0-9]{2,})$ && ${BASH_REMATCH[1]} -ge 36 &&
   ${runtime_fields[5]} == "$runtime_root" ]] ||
  die "APP_PYTHON must be regular-GIL CPython $APP_PYTHON_VERSION on Linux ARM64 with glibc 2.36 or newer"

runtime_record() {
  printf 'build=%s\nexecutable_sha256=%s\nlibpython_sha256=%s\n%s\n' \
    "$APP_PYTHON_BUILD" "$APP_PYTHON_SHA256" "$APP_LIBPYTHON_SHA256" "$runtime"
}
# Keep pre-migration SHA-only manifests. Scope replay to the measured runtime and host ABI.
runtime_key=$(runtime_record | sha256sum | cut -d ' ' -f 1)
resolved="$STATE/resolved/$target.$runtime_key.txt"

use_main_exe_helper=false
if ! "$stage_only"; then preflight_process_executable; fi
active=$(readlink .venv || true)
active_release=${active%/venv}
if ! "$stage_only" && [[ $current == "$target" && $active_release == "$STATE/releases/$target."* &&
      $active == "$active_release/venv" && -f $active_release/verified && -f $resolved ]] &&
   [[ $(digest "$resolved") == "$APP_DEPENDENCIES_SHA256" && .venv/bin/python -ef $APP_PYTHON ]] &&
   cmp -s -- "$active_release/interpreter.txt" <(runtime_record) &&
   [[ $(runtime_identity .venv/bin/python) == "$runtime" ]] &&
   cmp -s -- "$resolved" "$active_release/resolved.txt" &&
   cmp -s -- "$RUNTIME_ENV" <(runtime_env) && cmp -s -- "$DROPIN" <(runtime_dropin) &&
   installed=$(freeze .venv/bin/python) && [[ $installed == "$(cat "$resolved")" ]] &&
   check_dependencies .venv/bin/python && probe "$((SECONDS + HEALTHCHECK_TIMEOUT_SECONDS))" expected "$version" "${target:0:7}"; then
  log "Already deployed and verified: $target"
  exit 0
fi

release=$(mktemp -d "$STATE/releases/$target.XXXXXX")
previous="$release/previous"
stage="$release/source"
log "Staging $target in $release"
mkdir -p -- "$stage" "$release/smoke-home" "$previous"
git archive "$target" | tar -xf - -C "$stage"
uv --no-config venv --no-python-downloads --python "$APP_PYTHON" "$release/venv"
candidate="$release/venv/bin/python"
[[ $candidate -ef $APP_PYTHON && $(runtime_identity "$candidate") == "$runtime" ]] ||
  die "Candidate venv does not use the approved interpreter"
runtime_record > "$release/interpreter.txt"
constraints=()
if [[ -f $resolved ]]; then
  constraints=(-c "$resolved")
fi
uv --no-config pip install --no-python-downloads --only-binary :all: --python "$candidate" -r "$stage/requirements.txt" "${constraints[@]}"
check_dependencies "$candidate"
freeze "$candidate" > "$release/resolved.txt"
if [[ -f $resolved ]]; then
  cmp -- "$resolved" "$release/resolved.txt" || die "Candidate differs from recorded resolution for $target"
fi
resolution_digest=$(digest "$release/resolved.txt")
if ! "$stage_only" && [[ $resolution_digest != "$APP_DEPENDENCIES_SHA256" ]]; then
  die "Candidate dependency digest differs from the approved resolution for $target"
fi

(
  cd -- "$stage"
  timeout 60s env -i HOME="$release/smoke-home" PATH=/usr/bin:/bin \
    PYTHON_DOTENV_DISABLED=1 OBSIDIAN_JOBS_DB_PATH="$release/smoke-home/jobs.db" \
    OPENROUTER_BASE_URL=http://127.0.0.1:1 OPENROUTER_API_KEY=deployment-smoke \
    APP_VERSION="$version" COMMIT_SHA="$target" "$candidate" - <<'PY'
import os
import re
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

for line in Path("requirements.txt").read_text().splitlines():
    requirement = line.partition("#")[0].strip()
    if not requirement:
        continue
    match = re.fullmatch(r"([\w.-]+)(?:==([\w.+!-]+))?", requirement)
    if match is None:
        raise SystemExit(f"Unsupported direct requirement for deployment validation: {requirement}")
    package, pin = match.groups()
    installed = version(package)
    if pin is not None and installed != pin:
        raise SystemExit(f"Expected {package}=={pin}, found {installed}")

network_disabled = AssertionError("Network disabled in deployment smoke test")
with patch("socket.socket.connect", side_effect=network_disabled), \
     patch("socket.socket.connect_ex", side_effect=network_disabled):
    from fastapi.testclient import TestClient
    from app import app

    with patch("app.health_check") as upstream, TestClient(app) as client:
        for endpoint in ("/health/live", "/health/ready"):
            assert client.get(endpoint).status_code == 200, endpoint
        upstream.assert_called_once()
        response = client.get("/version")
        assert response.status_code == 200
        assert response.json()["app_version"] == os.environ["APP_VERSION"]
        assert response.json()["commit_sha"] == os.environ["COMMIT_SHA"][:7]
PY
)
rm -rf -- "$stage" "$release/smoke-home"

if "$stage_only"; then
  log "Staged $target in $release (no cutover)"
  log "APP_DEPENDENCIES_SHA256=$resolution_digest"
  exit 0
fi

runtime_env > "$release/runtime-env"
runtime_dropin > "$release/dropin"
printf '%s\n' "$current" > "$release/last-deploy"
printf '%s\n' "$current" > "$previous/head"
git symbolic-ref --quiet --short HEAD > "$previous/branch" || [[ $? == 1 ]]
if present "$RUNTIME_ENV"; then cp -a -- "$RUNTIME_ENV" "$previous/runtime-env"; fi
if present "$LAST_DEPLOY"; then cp -a -- "$LAST_DEPLOY" "$previous/last-deploy"; fi
if present "$DROPIN"; then
  require_sudo cp -a -- "$DROPIN" "$previous/dropin"
  sudo_run cp -a -- "$DROPIN" "$previous/dropin"
fi
if ! request 3 "$VERSION_URL" > "$previous/version.json" ||
   ! check_version baseline "${current:0:7}" < "$previous/version.json"; then
  rm -- "$previous/version.json"
fi

clean_tree && [[ $(git rev-parse HEAD) == "$current" ]] ||
  die "Tracked working tree changed during candidate validation"
check_new_paths "$current" "$target" || die "Unsafe target checkout"
update_dropin=false
preflight_sudo deploy

log "Switching source and environment to $target"
trap finish EXIT
trap 'exit 1' HUP INT TERM
ln -s -- "$release" "$PENDING"
service stop
git checkout --detach --no-overwrite-ignore "$target"
[[ $(git rev-parse HEAD) == "$target" ]] || die "Checkout does not match $target"
mv -T -- .venv "$previous/venv"
ln -s -- "$release/venv" .venv
restore_file "$release/runtime-env" "$RUNTIME_ENV"
restore_file "$release/last-deploy" "$LAST_DEPLOY"
if "$update_dropin"; then write_dropin "$release/dropin"; fi
sudo_run systemctl daemon-reload
service start
wait_for_release expected "$version" "${target:0:7}" || die "Health or version verification failed for $target"
if [[ ! -f $resolved ]]; then
  cp -- "$release/resolved.txt" "$release/resolved.tmp"
  mv -T -- "$release/resolved.tmp" "$resolved"
fi
touch "$release/verified"
rm -- "$PENDING"
log "Deployment verified: $current -> $target (release ${release##*/})"
