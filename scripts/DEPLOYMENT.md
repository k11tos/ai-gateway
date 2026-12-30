# Raspberry Pi deployment

Use the **Deploy to Raspberry Pi** manual GitHub Actions workflow after
separate operator approval. Supply the approved full commit SHA and dependency
digest. Select a workflow ref and deployment branch at that exact commit.
The runner and the Pi each check the branch tip against the approved SHA.

## Prerequisites

- The existing repository has an `origin` remote, a clean tracked index and
  working tree, and an executable `.venv/bin/python`. The deploy user owns the
  checkout and can fetch from `origin` in a noninteractive SSH session. Avoid
  local Git changes while deployment or recovery is in progress.
- The Pi has Debian Python 3.11 on `PATH` for host checks and recovery, uv on
  `PATH` or in `~/.local/bin/uv`, Bash,
  Git, curl, tar, GNU coreutils and flock. The deploy user has noninteractive
  sudo access for the existing `ai-gateway` systemd service and its managed
  `10-deploy-runtime-env.conf` drop-in. Cutover and rollback require a
  demonstrably passwordless rule for each exact command they will run as root.
  This includes `systemctl stop/start/is-active ai-gateway`, `systemctl
  daemon-reload` and, as needed, the managed drop-in backup, directory creation,
  installation, restoration or removal. Sudo invocations use `-n -k` to avoid
  prompts and ignore a cached credential. Policy checks run before the service
  is stopped. The service must be able to traverse the deploy user's private
  release directory. An existing service running as the deploy user or as root
  can use it. If a non-root deploy user manages a service that runs under a
  different UID, provision the process identity helper below before cutover.
- Before a separately approved Pi exercise, check architecture, libc, available
  RAM, current service memory and free disk space while the service is running.

  ```sh
  uname -m
  getconf GNU_LIBC_VERSION
  python3.11 --version
  "$HOME/.local/bin/uv" --version
  free -h
  df -h .
  systemctl show ai-gateway -p MemoryCurrent -p MemoryMax -p User
  ```

  The candidate overlaps the live service and last-known-good venv on disk.
  uv uses binary wheels, at most two concurrent downloads, and one installer
  worker. It fails during staging when a compatible wheel is unavailable.
  Compare available RAM and disk with the measured native staging peak. Keep
  room for the live service, rollback venv, uv cache, candidate, and private
  database backup. Defer the stage if the machine is under memory or swap
  pressure or lacks room for those copies. To check wheel availability on
  another machine, use regular-GIL CPython 3.14.11 and the Pi's libc baseline.

  ```bash
  wheel_check=$(mktemp -d)
  uv --no-config pip install --python "$(command -v python3.14)" \
    --target "$wheel_check" --python-platform aarch64-manylinux_2_36 \
    --only-binary :all: -r requirements.txt
  ```

  This checks wheel availability and compatibility tags. Confirm imports and
  startup in native ARM64 Debian 12 staging. Measure resource use on the
  intended Pi during a separately approved staging exercise.

### Provision the process identity helper for a different service UID

Linux restricts access to the executable of a process owned by another UID.
For this configuration, a host administrator installs the reviewed
`scripts/ai-gateway-main-exe` from an administrator-controlled copy. Run this
command as root during approved host provisioning.

```sh
install -o root -g root -m 0755 -- /path/to/reviewed/ai-gateway-main-exe /usr/local/sbin/ai-gateway-main-exe
```

Add the following exact command to the deploy account's sudoers policy using
`visudo`. Replace `deploy_user` with that account's login. The empty argument
list limits the rule to running the helper with no arguments.

```sudoers
deploy_user ALL=(root) NOPASSWD: /usr/local/sbin/ai-gateway-main-exe ""
```

The helper reports only the device and inode of the running `ai-gateway`
MainPID executable. Deployment checks its exact passwordless sudo rule before
cutover, and uses the reported identity to verify the approved interpreter.
Deployments running as root or under the service UID inspect the process
directly. Isolated staging and rollback can run independently of the helper.

### Provision the application interpreter separately

Use the Astral Python Build Standalone regular-GIL CPython 3.14.11 ARM64 GNU
archive from the pinned release. The following downloads one archive to a
private directory and preserves an existing versioned installation.
[Python Build Standalone 20261215](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)

```bash
set -euo pipefail
umask 077
parent="$HOME/.local/share/ai-gateway"
root="$parent/cpython-3.14.11+20261215"
archive=cpython-3.14.11+20261215-aarch64-unknown-linux-gnu-install_only.tar.gz
mkdir -p -- "$parent"
provision=$(mktemp -d "$parent/provision.XXXXXX")
cd -- "$provision"
curl -fLsS --max-time 120 "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/$archive" -o "$archive"
printf '%s  %s\n' 5426f31ae33f3ace9fed4fea4a381ba8d2592792778933de9e44ca20e2a1805c "$archive" | sha256sum -c
tar -xzf "$archive"
[[ ! -e "$root" && ! -L "$root" ]]
mv -T -n -- python "$root"
[[ ! -e python ]]
"$root/bin/python3.14" -VV
```

Keep the runtime at that path while any release venv references it. Use the
default path above for workflow deployments. For local staging or manual
deploy, `APP_PYTHON` can point to the same verified build at an absolute path.
Deployment checks the executable and shared library digests, then checks the
patch, ABI, architecture, glibc and GIL. Debian's system Python continues to
serve the host. Save the archive and record its digest with the stage.

### Stage and review the candidate

Check out the proposed branch in a disposable clone on an authorized ARM64
Debian 12 host. With `reviewed_sha` and `reviewed_branch` set, run:

```bash
APP_DIR="$PWD" BRANCH="$reviewed_branch" COMMIT_SHA="$reviewed_sha" \
  bash scripts/deploy.sh --stage-only
```

The stage archives the exact Git target, builds a binary-only venv, and
smoke-tests with synthetic data and a stubbed provider. It leaves service state
and live data alone. Review the release's `interpreter.txt`, `resolved.txt`,
and reported `APP_DEPENDENCIES_SHA256`. Record the full commit, archive and
dependency digests, interpreter identity, and native test results together.
Run the full suite on both runtimes and the synthetic database check with
`python3.11 tests/check_sqlite_runtime.py OLD_PYTHON NEW_PYTHON` using the two
interpreter paths. Keep the stage records for operator approval.

### Inspect sudo authorization without changing service state

From the deploy account, inspect the exact command named in a preflight error.
These example queries neither run the command nor refresh sudo credentials.

```sh
LC_ALL=C sudo -n -k -ll -u root -- systemctl stop ai-gateway
LC_ALL=C sudo -n -k -ll
```

On Debian Bookworm, a successful command-specific listing prints only the
resolved command and arguments. The script also checks the ordered verbose
local sudoers listing for an effective `Options: !authenticate` rule. Newer
sudo versions can include the matching entry and the `Matched:` line in the
command-specific listing. Bookworm's fallback accepts literal executable paths
and simple argument globs and aborts when it cannot determine the effective
rule, for example with an overlapping unsupported expression or scoped Defaults.

With mixed `PASSWD` and `NOPASSWD` entries, `sudo -n -k -v` can fail because
Debian's default `verifypw=all` applies to global credential validation.
Inspect the rule for each reported command. A path-only listing or an existing
credential cache is insufficient evidence that the command is passwordless.

## Approved manual deployment

Before approving cutover, record the running release identity and preserve the
existing interpreter, venv, configuration, and recovery script. Create a
private, consistent SQLite backup using the online backup API, which includes
committed WAL state. Resolve `db_path` privately from the service configuration
and set `backup_dir` to a new directory owned by the service account.

```bash
set -euo pipefail
umask 077
mkdir -m 700 -- "$backup_dir"
python3.11 - "$db_path" "$backup_dir/jobs.db" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

source = Path(sys.argv[1]).resolve(strict=True).as_uri() + '?mode=ro'
with closing(sqlite3.connect(source, uri=True)) as db, closing(sqlite3.connect(sys.argv[2])) as backup:
    db.backup(backup, pages=128)
    if backup.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise SystemExit('Backup integrity check failed')
PY
```

Record the verified backup's location and digest privately. A failed backup or
missing approval leaves the service on its current release.

On the Pi, pick the full SHA of a reviewed commit containing the new
`scripts/deploy.sh`. Keep a separate copy of that script for recovery in case
the deployed checkout changes.

```bash
cd "$HOME/Documents/ai-gateway"
git fetch --no-tags origin refs/heads/main
git rev-parse --verify 'FETCH_HEAD^{commit}'
```

Compare the printed SHA with GitHub before running the following commands.
Set `reviewed_sha` to the full SHA you approved.

```bash
reviewed_sha='<reviewed full SHA>'
approved_dependencies='<APP_DEPENDENCIES_SHA256 from the approved stage>'
deploy_script=$(mktemp "$HOME/ai-gateway-deploy.XXXXXX")
git show "${reviewed_sha}:scripts/deploy.sh" > "$deploy_script" &&
  bash -n "$deploy_script" &&
  APP_DIR="$PWD" BRANCH=main COMMIT_SHA="$reviewed_sha" \
    APP_DEPENDENCIES_SHA256="$approved_dependencies" bash "$deploy_script"
```

The script stages source from Git, creates a Python 3.14.11 venv at its permanent
path under `.deploy/releases/`, checks dependency consistency and exact direct
pins, and smoke-tests import, startup, health and version with an isolated
environment and stubbed upstream. It checks the resolution against the
approved stage digest. The service keeps running during these
checks. Cutover stops only `ai-gateway`, detaches the checkout at the selected
SHA, switches `.venv`, writes metadata and starts the service. It checks HTTP
200 for liveness, readiness and version, and checks the exact generated app
version and short SHA exposed by `/version`. The runtime env file records the
full SHA. It also checks the systemd MainPID executable against the approved
interpreter. Live readiness uses the existing upstream readiness probe. After
cutover, confirm MainPID, `/version`, private liveness/readiness, and absence of
`.deploy/pending`. Verify the backup and rollback snapshot are still available.

Each verified release retains its complete dependency version list in
`resolved.txt` and records the exact build and runtime facts in
`interpreter.txt`. The first verified install saves the dependency list as
`.deploy/resolved/<full-sha>.<runtime-identity-digest>.txt`. Older SHA-only
manifests are retained. Rebuilding that commit and runtime constrains
all dependencies to those versions and verifies the resulting list. A fresh
host or first deployment of a different commit or runtime resolves against the
package index during staging. A digest mismatch aborts before the service stops.
These files pin versions for replay and leave wheel selection to uv.
`requirements.txt` retains the direct pins, including httpx2. An identical
healthy release with matching interpreter metadata, process executable, and
dependency checks skips installation and restart.

## Recovery

If cutover or verification fails, the script attempts to restore the prior
checkout, its exact `.venv` entry, the deployment metadata and the managed
drop-in. It starts the restored release and verifies health plus the previous
`/version` values when available. Exit status **1** reports a failed deployment,
including one followed by a verified automatic rollback. Exit status **2**
reports a failed rollback and leaves the pending journal in place. A pending
journal also remains if the deployment process is killed during cutover.
Exit status **3** means the previous checkout and venv were restored and the
service passed health checks, but the earlier `/version` response did not
provide usable version metadata for that checkout.
The completed restore clears the pending journal. Compare the running version
with trusted metadata for the previous release before treating it as verified.

Use the saved `deploy_script` from the approved manual procedure or extract the
same reviewed script used by the workflow. For interrupted deployments, use
the release named by `.deploy/pending`. For an intentional rollback of a healthy
deployment, use the release ID printed by that deployment.

Rollback uses the host's Python 3.11 and can run when the new interpreter is
missing. Preserve the current database during ordinary code/runtime rollback.
Treat a database restore as a separate recovery action because replacing it
can discard newer writes.

```bash
cd "$HOME/Documents/ai-gateway"
readlink .deploy/pending  # For an interrupted deployment
release_id='<release ID, the last component of the path>'
APP_DIR="$PWD" bash "$deploy_script" --rollback "$release_id"
git rev-parse HEAD
readlink -f .venv
systemctl is-active ai-gateway
curl --fail --max-time 30 http://127.0.0.1:8000/health/live
curl --fail --max-time 30 http://127.0.0.1:8000/health/ready
curl --fail --max-time 30 http://127.0.0.1:8000/version
```

Use the same `HEALTH_URL` override for deployment and rollback if the service is
on another port or path. Compare HEAD with
`.deploy/releases/<release-id>/previous/head` and the version response with
`previous/version.json` if it exists. If recovery still fails, inspect
`git status --short`, the saved `previous/` directory and
`sudo journalctl -u ai-gateway -n 60 --no-pager`. Resolve the reported checkout,
filesystem or service problem before rerunning the same rollback. Leave the
journal and backups in place while diagnosing and avoid `git reset --hard`
or `git clean`.

## Backup retention

The script retains candidates and rollback snapshots for operator review.
During cleanup, hold `.deploy/lock` with flock and wait until recovery has
finished. Keep the active venv, its release directory and rollback snapshot,
the last-known-good release, and every venv path referenced by a retained
rollback snapshot. Check `readlink -f .venv` first. For a saved relative
`previous/venv` symlink, interpret its target from the app directory where the
symlink will be restored. Leave `.deploy/resolved/` in place for replay. Remove
only reviewed, inactive and unreferenced release directories. A rollback moves
a saved physical venv back to its original path before starting it.

## Local checks

From each Python 3.11 and 3.14 environment with the requirements installed:

```sh
bash -n scripts/deploy.sh
sh -n scripts/ai-gateway-main-exe
PYTHON_DOTENV_DISABLED=1 OPENROUTER_BASE_URL=http://127.0.0.1:1 \
  OPENROUTER_API_KEY=isolated-test python -m pytest -q
```

Deployment tests use temporary Git repositories and mock the installer,
systemd and HTTP responses. The PR workflow stages the reviewed ARM64
interpreter in an isolated Debian 12 container on a native ARM runner. Pi
resource checks, backup verification, and cutover remain operator steps.
