# Raspberry Pi deployment

Use the **Deploy to Raspberry Pi** manual GitHub Actions workflow from a
reviewed ref containing the current deployment script. Select the branch to
deploy, normally `main`. The runner resolves the branch tip and passes its full
SHA to the Pi. If the Pi fetches a different SHA, dispatch again only after
reviewing the new branch tip.

## Prerequisites

- The existing repository has an `origin` remote, a clean tracked index and
  working tree, and an executable `.venv/bin/python`. The deploy user owns the
  checkout and can fetch from `origin` in a noninteractive SSH session. Avoid
  local Git changes while deployment or recovery is in progress.
- The Pi has Python 3.11 on `PATH`, uv on `PATH` or in `~/.local/bin/uv`, Bash,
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
  can use it.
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
  Before deploying a changed dependency set, a wheel check on another machine
  can target Python 3.11 and the Pi's ARM64 libc baseline. Run this from the
  proposed checkout with Python 3.11 available. Use `aarch64-manylinux_2_28`
  only if the Pi has glibc 2.28 or newer.

  ```bash
  wheel_check=$(mktemp -d)
  uv --no-config pip install --python "$(command -v python3.11)" \
    --target "$wheel_check" --python-platform aarch64-manylinux_2_28 \
    --only-binary :all: -r requirements.txt
  ```

  This checks wheel availability and compatibility tags. Use the approved Pi
  exercise to confirm real startup and resource usage.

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
deploy_script=$(mktemp "$HOME/ai-gateway-deploy.XXXXXX")
git show "${reviewed_sha}:scripts/deploy.sh" > "$deploy_script" &&
  bash -n "$deploy_script" &&
  APP_DIR="$PWD" BRANCH=main COMMIT_SHA="$reviewed_sha" bash "$deploy_script"
```

The script stages source from Git, builds a Python 3.11 venv at its permanent
path under `.deploy/releases/`, checks dependency consistency and exact direct
pins, and smoke-tests import, startup, health and version with an isolated
environment and stubbed upstream. The service keeps running during these
checks. Cutover stops only `ai-gateway`, detaches the checkout at the selected
SHA, switches `.venv`, writes metadata and starts the service. It checks HTTP
200 for liveness, readiness and version, and checks the exact generated app
version and short SHA exposed by `/version`. The runtime env file records the
full SHA. Live readiness uses the existing upstream readiness probe.

Each verified release retains its complete dependency version list in
`resolved.txt`. The first verified install of a commit saves that list as
`.deploy/resolved/<full-sha>.txt`. Rebuilding that commit on this host constrains
all dependencies to those versions and verifies the resulting list. A fresh
host or first deployment of a different commit resolves against the package
index. These files pin versions for replay and leave wheel selection to uv.
`requirements.txt` retains the direct pins, including httpx2. An identical
healthy release with matching metadata and dependency checks skips installation
and restart.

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

From a Python 3.11 environment with the requirements installed:

```sh
bash -n scripts/deploy.sh
python -m pytest -q
```

Deployment tests use temporary Git repositories and mock the installer,
systemd and HTTP responses.
