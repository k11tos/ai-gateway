"""Exercise deploy.sh against local Git repositories with no system services."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/deploy.sh"
MAIN_EXE_HELPER = SCRIPT.with_name("ai-gateway-main-exe")

MOCK = r'''
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
command = Path(sys.argv[0]).name
app = Path(os.environ["APP_DIR"])
state = Path(os.environ["DEPLOY_TEST_STATE"])
events = state / "events"
failure = os.environ.get("DEPLOY_TEST_FAILURE", "")
denied = os.environ["DEPLOY_TEST_DENIED_SUDO"]
bad_baseline = os.environ["DEPLOY_TEST_BAD_BASELINE"]
root_service = os.environ["DEPLOY_TEST_ROOT_SERVICE"] == "1"
main_exe_helper = str(state / "ai-gateway-main-exe")
active = state / "active"
candidate = (app / ".venv").is_symlink() and "/.deploy/releases/" in os.readlink(app / ".venv")

def record(event):
    with events.open("a") as handle:
        print(event, file=handle)

if command == "sudo":
    # A mixed policy permits listing even when a particular command requires
    # authentication. Requiring -k on listings and execution models a session
    # where in-scope operations cannot borrow a cached credential.
    assert args[:2] == ["-n", "-k"]
    args = args[2:]
    if args == ["-v"]:
        print("sudo: a password is required", file=sys.stderr)
        sys.exit(1)

    detail = os.environ["DEPLOY_TEST_SUDO_DETAIL"]
    rejected = os.environ["DEPLOY_TEST_SUDO_REJECTION"]
    rules = [
        ("authenticate", ["ALL"]),
        ("!authenticate", [
            "/usr/bin/systemctl stop ai-gateway", "/usr/bin/systemctl start ai-gateway",
            "/usr/bin/systemctl is-active ai-gateway", "/usr/bin/systemctl daemon-reload",
            "/usr/bin/cp -a -- *", "/usr/bin/cp -a --remove-destination -- *",
            "/usr/bin/mkdir -p -- *", "/usr/bin/install -m 0644 -- *", "/usr/bin/rm -- *",
            f'{main_exe_helper} ""',
        ]),
    ]
    if rejected in {"password", "ambiguous"}:
        spec = (denied if denied.startswith("/") else "/usr/bin/" + denied) + "*"
        if rejected == "ambiguous":
            spec = spec[:-2] + "[[:print:]]"
        rules.append(("authenticate", [spec]))

    def entry(option, specs, source=""):
        return (f"Sudoers entry:{source}\n    RunAsUsers: root\n    Options: {option}\n"
                "    Commands:\n" + "\n".join("\t" + spec for spec in specs))

    if args == ["-ll"]:
        assert not detail
        print("User deploy may run the following commands on fixture:\n")
        print("\n\n".join(entry(option, specs) for option, specs in rules))
        sys.exit(0)

    listing = args[:1] == ["-ll"]
    if listing:
        args = args[1:]
    assert args[:3] == ["-u", "root", "--"]
    args = args[3:]
    command_line = " ".join(args)
    if denied and command_line.startswith(denied) and rejected == "denied":
        sys.exit(1)
    matched = command_line if args[0].startswith("/") else "/usr/bin/" + command_line
    if listing:
        if detail:
            for option, specs in reversed(rules):
                spec = next((spec for spec in specs if spec == "ALL"
                             or spec == f'{matched} ""' or fnmatch.fnmatchcase(matched, spec)), None)
                if spec:
                    print(entry(option, [spec], " /etc/sudoers.d/deploy"))
                    print(f"    Matched: {matched}")
                    break
        else:
            print(matched)
        sys.exit(0)
    if denied and command_line.startswith(denied):
        raise AssertionError(f"Attempted to execute without non-cached authorization: {command_line}")
    if args[0] == main_exe_helper:
        assert args == [main_exe_helper] and root_service
        record("main-exe")
    os.execvp(args[0], args)
elif command == "id":
    if args == ["-u", "--", "root"]:
        print(0)
    else:
        assert args in (["-u"], ["-u", "--", "deploy"])
        print(1001)
elif command == "systemctl":
    action = args[0]
    if action == "show":
        if args == ["show", "-p", "User", "--value", "ai-gateway"]:
            print("" if root_service else "deploy")
            sys.exit(0)
        assert args == ["show", "-p", "MainPID", "--value", "ai-gateway"]
        print(123 if active.exists() else 0)
        sys.exit(0)
    if action != "daemon-reload":
        assert args[1:] == ["ai-gateway"]
    if action == "is-active":
        sys.exit(0 if active.exists() else 1)
    record(action)
    if action == "stop":
        active.unlink(missing_ok=True)
    if action == "start":
        assert (app / ".venv/bin/python").exists()
        if (candidate and failure in {"start", "rollback"}) or (not candidate and failure == "rollback"):
            sys.exit(1)
        active.touch()
        process_exe = state / "proc/123/exe"
        process_exe.unlink(missing_ok=True)
        interpreter = state / "bin/python3.11" if candidate and failure == "running" else app / ".venv/bin/python"
        process_exe.symlink_to(interpreter.resolve())
elif command == "curl":
    assert active.exists()
    endpoint = args[-1]
    if endpoint.endswith("/health/ready") and candidate and failure == "health":
        sys.exit(22)
    if endpoint.endswith("/version"):
        values = dict(line.split("=", 1) for line in (app / ".deploy-runtime.env").read_text().splitlines())
        commit = values["COMMIT_SHA"][:7]
        if bad_baseline and not candidate and "stop" not in events.read_text().splitlines():
            if bad_baseline == "missing":
                sys.exit(22)
            assert bad_baseline == "unavailable"
            values["APP_VERSION"] = commit = "unavailable"
        elif (candidate and failure == "version") or (not candidate and bad_baseline):
            commit = "badcafe"
        print(json.dumps({"app_version": values["APP_VERSION"], "commit_sha": commit}))
    print("\n200", end="")
elif command == "uv":
    assert args.pop(0) == "--no-config"
    if args[0] == "venv":
        record("venv")
        assert "--no-python-downloads" in args
        interpreter = Path(args[args.index("--python") + 1])
        assert interpreter == state / "runtime/bin/python3.14"
        venv = Path(args[-1])
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(interpreter)
        (venv / "bin" / "uvicorn").write_text(f"#!{venv}/bin/python\n")
    else:
        assert args.pop(0) == "pip"
        action = args[0]
        manifest = Path(args[args.index("--python") + 1]).parent.parent / "installed.txt"
        if action == "install":
            assert "--no-python-downloads" in args
            assert args[args.index("--only-binary") + 1] == ":all:"
            assert not candidate or active.exists()
            record("install")
            if failure == "install":
                sys.exit(1)
            if "-c" in args:
                record("replay")
                manifest.write_text(Path(args[args.index("-c") + 1]).read_text())
            else:
                manifest.write_text("example==1\n")
        elif action == "check":
            assert manifest.exists()
            if failure == "check":
                sys.exit(1)
        elif action == "freeze":
            print(manifest.read_text(), end="")
        else:
            raise AssertionError(args)
else:
    raise AssertionError(command)
'''

APP = """
import os
from pathlib import Path
from fastapi import FastAPI

assert os.environ["OPENROUTER_API_KEY"] == "deployment-smoke"
assert not Path(".env").exists()
assert not Path("data/live.db").exists()
app = FastAPI()

def health_check():
    raise AssertionError("candidate must stub the provider health check")

@app.get("/health/live")
def live():
    return {"status": "ok"}

@app.get("/health/ready")
def ready():
    health_check()
    return {"status": "ok"}

@app.get("/version")
def version():
    return {"app_version": os.environ["APP_VERSION"], "commit_sha": os.environ["COMMIT_SHA"][:7]}
"""


class Deployment:
    def __init__(self, directory):
        self.remote = directory / "remote"
        self.checkout = directory / "checkout"
        self.state = directory / "test-state"
        self.state.mkdir()
        binaries = self.state / "bin"
        binaries.mkdir()
        self.executable(binaries / "python3.11", f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        self.host_python = binaries / "python3.11"
        runtime = self.state / "runtime"
        self.app_python = runtime / "bin/python3.14"
        self.app_python.parent.mkdir(parents=True)
        (runtime / "lib").mkdir()
        (runtime / "lib/libpython3.14.so.1.0").write_text("fixture libpython\n")
        (self.state / "proc/123").mkdir(parents=True)
        self.executable(self.app_python, f"""#!/bin/sh
failure=$(cat {shlex.quote(str(self.state / 'failure'))})
if [ "$1" = -I ]; then
    version='3.14.11'
    gil='0 1'
    case "$failure" in
        wrong-runtime) version='3.11.17' ;;
        free-threaded) gil='1 0' ;;
    esac
    printf '%s\\n' "cpython $version final" 'Linux aarch64 cpython-314-aarch64-linux-gnu' \\
        "$gil" 'glibc 2.36' 'SQLite 3.55.0' {shlex.quote(str(runtime))}
    exit 0
fi
if [ "$failure" = import ]; then
    printf '%s\\n' 'fixture import failure' >&2
    exit 1
fi
exec {shlex.quote(sys.executable)} "$@"
""")
        mock = binaries / "mock"
        self.executable(mock, "#!/usr/bin/env python3.11\n" + MOCK)
        for command in ("curl", "id", "sudo", "systemctl", "uv"):
            (binaries / command).symlink_to(mock)
        self.main_exe_helper = self.state / MAIN_EXE_HELPER.name
        self.executable(self.main_exe_helper, MAIN_EXE_HELPER.read_text().replace(
            "/usr/bin/systemctl", shlex.quote(str(binaries / "systemctl")),
        ).replace('/proc/$pid/exe', f'{self.state}/proc/$pid/exe'))
        # Use a separate proc view for the unprivileged deploy script to emulate
        # Linux denying /proc/PID/exe dereferencing across UIDs.
        (self.state / "unprivileged-proc").symlink_to(self.state / "proc")
        self.dropin_dir = self.state / "ai-gateway.service.d"
        self.dropin_dir.mkdir()
        self.dropin = self.dropin_dir / "10-deploy-runtime-env.conf"
        self.dropin.write_text("legacy deploy dropin\n")
        (self.dropin_dir / "20-custom.conf").write_text("keep custom dropin\n")
        self.script = self.state / "deploy.sh"
        source = SCRIPT.read_text().replace(
            "SYSTEMD_DIR=/etc/systemd/system/ai-gateway.service.d",
            f"SYSTEMD_DIR={shlex.quote(str(self.dropin_dir))}",
        ).replace('/usr/local/sbin/ai-gateway-main-exe', shlex.quote(str(self.main_exe_helper))
        ).replace('/proc/$pid/exe', f'{shlex.quote(str(self.state))}/unprivileged-proc/$pid/exe')
        for name, file in {
            "APP_PYTHON_SHA256": self.app_python,
            "APP_LIBPYTHON_SHA256": runtime / "lib/libpython3.14.so.1.0",
        }.items():
            start = source.index(f"{name}=") + len(name) + 1
            source = source[:start] + hashlib.sha256(file.read_bytes()).hexdigest() + source[start+64:]
        self.script.write_text(source)
        self.env = {
            **os.environ, "APP_DIR": str(self.checkout), "HOME": str(self.state),
            "DEPLOY_TEST_STATE": str(self.state), "PATH": f"{binaries}:{os.environ['PATH']}",
            "STARTUP_WAIT_SECONDS": "0", "HEALTHCHECK_TIMEOUT_SECONDS": "2",
            "APP_PYTHON": str(self.app_python),
            "APP_DEPENDENCIES_SHA256": hashlib.sha256(b"example==1\n").hexdigest(),
            "HEALTHCHECK_INTERVAL_SECONDS": "1", "OPENROUTER_API_KEY": "live-test-secret",
            "GIT_AUTHOR_NAME": "Deployment Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Deployment Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        (self.state / "active").touch()
        self.git(directory, "init", "-q", "-b", "main", str(self.remote))
        (self.remote / "app.py").write_text(APP)
        (self.remote / "requirements.txt").write_text("pytest\n")
        (self.remote / ".gitignore").write_text(".env\n.venv\n.deploy/\nlocal.py\n")
        self.old = self.commit("legacy source")
        self.git(directory, "clone", "-q", str(self.remote), str(self.checkout))
        (self.remote / "app.py").write_text(APP + "\n# New source\n")
        (self.remote / ".python-version").write_text("3.14.11\n")
        self.target = self.commit("target source")
        (self.checkout / ".env").write_text("OPENROUTER_API_KEY=live-test-secret\n")
        (self.checkout / "data").mkdir()
        (self.checkout / "data/live.db").write_text("live data\n")
        self.physical = self.checkout / ".venv"
        (self.physical / "bin").mkdir(parents=True)
        (self.physical / "bin/python").symlink_to(binaries / "python3.11")
        (self.physical / "original").touch()
        self.runtime = self.checkout / ".deploy-runtime.env"
        self.original_runtime = f"APP_VERSION=legacy\nCOMMIT_SHA={self.old}\n"
        self.runtime.write_text(self.original_runtime)
        self.last_deploy = self.checkout / ".last_deploy_commit"
        self.last_deploy.write_text("original rollback metadata\n")

    @staticmethod
    def executable(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def git(self, directory, *args):
        return subprocess.run(
            ["git", *args], cwd=directory, env=self.env,
            text=True, capture_output=True, check=True,
        ).stdout.strip()

    def commit(self, message):
        self.git(self.remote, "add", ".")
        self.git(self.remote, "commit", "-qm", message)
        return self.git(self.remote, "rev-parse", "HEAD")

    def run(self, *args, failure="", sha=None, denied_sudo="", sudo_rejection="denied",
            sudo_detail="", bad_baseline="", root_service=False, **overrides):
        (self.state / "failure").write_text(failure)
        proc_view = self.state / "unprivileged-proc"
        proc_view.unlink()
        proc_view.symlink_to(self.state / ("inaccessible" if root_service else "proc"))
        env = {
            **self.env, "DEPLOY_TEST_FAILURE": failure, "COMMIT_SHA": sha or self.target,
            "DEPLOY_TEST_DENIED_SUDO": denied_sudo,
            "DEPLOY_TEST_SUDO_REJECTION": sudo_rejection,
            "DEPLOY_TEST_SUDO_DETAIL": sudo_detail,
            "DEPLOY_TEST_BAD_BASELINE": bad_baseline,
            "DEPLOY_TEST_ROOT_SERVICE": str(int(root_service)),
            **overrides,
        }
        return subprocess.run(
            ["bash", str(self.script), *args], env=env,
            capture_output=True, text=True, timeout=20,
        )

    def events(self):
        events = self.state / "events"
        return events.read_text().splitlines() if events.exists() else []

    def assert_runtime_data(self):
        assert (self.checkout / ".env").read_text() == "OPENROUTER_API_KEY=live-test-secret\n"
        assert (self.checkout / "data/live.db").read_text() == "live data\n"
        assert (self.dropin_dir / "20-custom.conf").read_text() == "keep custom dropin\n"

    def assert_restored(self, *, dropin=True):
        assert self.git(self.checkout, "rev-parse", "HEAD") == self.old
        assert self.git(self.checkout, "symbolic-ref", "--short", "HEAD") == "main"
        assert (self.physical / "original").exists()
        assert self.runtime.read_text() == self.original_runtime
        assert self.last_deploy.read_text() == "original rollback metadata\n"
        if dropin:
            assert self.dropin.read_text() == "legacy deploy dropin\n"
        else:
            assert not self.dropin.exists()
        assert (self.state / "active").exists()
        assert not (self.checkout / ".deploy/pending").is_symlink()
        self.assert_runtime_data()


@pytest.fixture
def deployment(tmp_path):
    return Deployment(tmp_path)


@pytest.mark.parametrize("symlink, detail", [(False, ""), (True, "verbose")])
def test_deploy_skip_and_manual_rollback_with_mixed_sudo_policy(deployment, symlink, detail):
    d = deployment
    if symlink:
        d.physical.rename(d.checkout / "existing-venv")
        d.physical.symlink_to("existing-venv")
    result = d.run(sudo_detail=detail)
    assert result.returncode == 0, result.stdout + result.stderr
    release = d.physical.resolve().parent
    assert d.git(d.checkout, "rev-parse", "HEAD") == d.target
    assert d.runtime.read_text() == f"APP_VERSION=main-{d.target[:12]}\nCOMMIT_SHA={d.target}\n"
    assert d.last_deploy.read_text() == f"{d.old}\n"
    assert (release / "resolved.txt").read_text() == "example==1\n"
    assert "cpython 3.14.11 final" in (release / "interpreter.txt").read_text()
    assert (d.physical / "bin/uvicorn").read_text() == f"#!{release}/venv/bin/python\n"
    assert (release / "previous/venv").is_symlink() == symlink
    d.assert_runtime_data()
    events = d.events()
    assert events == ["venv", "install", "stop", "daemon-reload", "start"]

    result = d.run(sudo_detail=detail)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Already deployed and verified" in result.stdout
    assert d.events() == events

    result = d.run("--rollback", release.name, sudo_detail=detail, APP_PYTHON="/missing")
    assert result.returncode == 0, result.stdout + result.stderr
    d.assert_restored()
    assert d.physical.is_symlink() == symlink
    if symlink:
        assert os.readlink(d.physical) == "existing-venv"


@pytest.mark.parametrize("detail", ["", "verbose"])
def test_deploy_and_noop_verify_root_owned_process(deployment, detail):
    d = deployment
    result = d.run(root_service=True, sudo_detail=detail)
    assert result.returncode == 0, result.stdout + result.stderr
    release = d.physical.resolve().parent
    assert d.events() == ["venv", "install", "stop", "daemon-reload", "start", "main-exe"]

    result = d.run(root_service=True, sudo_detail=detail)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Already deployed and verified" in result.stdout
    assert d.events().count("stop") == 1
    assert d.events().count("main-exe") == 2

    d.main_exe_helper.unlink()
    result = d.run("--rollback", release.name, root_service=True, sudo_detail=detail)
    assert result.returncode == 0, result.stdout + result.stderr
    d.assert_restored()


@pytest.mark.parametrize("rejection", ["missing", "denied", "password"])
def test_root_owned_process_preflight_fails_before_stopping_service(deployment, rejection):
    d = deployment
    if rejection == "missing":
        d.main_exe_helper.unlink()
    result = d.run(root_service=True, denied_sudo=str(d.main_exe_helper), sudo_rejection=rejection)
    assert result.returncode == 1, result.stdout + result.stderr
    assert ("Cross-UID process verification" if rejection == "missing" else "Noninteractive sudo") in result.stderr
    assert d.events() == []
    d.assert_restored()


def test_wrong_root_owned_process_executable_rolls_back(deployment):
    d = deployment
    result = d.run(root_service=True, failure="running")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Previous release restored and verified" in result.stdout
    assert d.events().count("main-exe") >= 1
    d.assert_restored()


def test_same_commit_package_drift_replays_recorded_resolution(deployment):
    d = deployment
    first = d.run()
    assert first.returncode == 0, first.stdout + first.stderr
    original_venv = d.physical.resolve()
    (d.physical / "installed.txt").write_text("example==0\n")
    result = d.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert d.physical.resolve() != original_venv
    assert (d.physical / "installed.txt").read_text() == "example==1\n"
    assert d.events().count("replay") == 1
    assert d.events().count("start") == 2


@pytest.mark.parametrize("failure", ["install", "check", "import"])
def test_candidate_failure_keeps_service_running(deployment, failure):
    result = deployment.run(failure=failure)
    assert result.returncode != 0
    assert deployment.events() == ["venv", "install"]
    deployment.assert_restored()


@pytest.mark.parametrize("failure", ["missing", "wrong-runtime", "free-threaded", "bad-provenance"])
def test_rejects_invalid_candidate_interpreter(deployment, failure):
    d = deployment
    if failure == "missing":
        d.app_python.unlink()
    elif failure == "bad-provenance":
        d.app_python.write_text(d.app_python.read_text() + "# different executable\n")
    result = d.run(failure=failure)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "APP_PYTHON" in result.stderr
    assert d.events() == []
    d.assert_restored()


def test_staging_validates_without_service_commands_and_reports_dependency_digest(deployment):
    d = deployment
    result = d.run("--stage-only", APP_DEPENDENCIES_SHA256="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert d.env["APP_DEPENDENCIES_SHA256"] in result.stdout
    assert d.events() == ["venv", "install"]
    d.assert_restored()


def test_unapproved_dependencies_keep_service_running(deployment):
    d = deployment
    result = d.run(APP_DEPENDENCIES_SHA256="0" * 64)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "dependency digest differs" in result.stderr
    assert d.events() == ["venv", "install"]
    d.assert_restored()


@pytest.mark.parametrize("wrong_runtime", ["installed", "running"])
def test_same_commit_wrong_runtime_does_not_skip(deployment, wrong_runtime):
    d = deployment
    first = d.run()
    assert first.returncode == 0, first.stdout + first.stderr
    original_venv = d.physical.resolve()
    old_manifest = d.checkout / ".deploy/resolved" / f"{d.target}.txt"
    old_manifest.write_text("legacy==1\n")
    executable = (d.physical / "bin/python" if wrong_runtime == "installed"
                  else d.state / "proc/123/exe")
    executable.unlink()
    executable.symlink_to(d.host_python)
    result = d.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Already deployed" not in result.stdout
    assert d.physical.resolve() != original_venv
    assert d.events().count("replay") == 1
    assert old_manifest.read_text() == "legacy==1\n"


def test_recovers_unverified_pending_cutover_without_candidate_python(deployment):
    d = deployment
    result = d.run()
    assert result.returncode == 0, result.stdout + result.stderr
    release = d.physical.resolve().parent
    (release / "verified").unlink()
    (d.checkout / ".deploy/pending").symlink_to(release)
    d.app_python.unlink()
    assert "needs recovery" in d.run().stderr
    result = d.run("--rollback", release.name)
    assert result.returncode == 0, result.stdout + result.stderr
    d.assert_restored()


@pytest.mark.parametrize(("denied", "rejection", "detail"), [
    ("systemctl start ai-gateway", "denied", ""),
    ("systemctl stop ai-gateway", "password", ""),
    ("systemctl stop ai-gateway", "password", "verbose"),
    ("systemctl is-active ai-gateway", "password", ""),
    ("systemctl daemon-reload", "ambiguous", ""),
    ("mkdir -p --", "denied", ""),
    ("install -m 0644", "denied", ""),
    ("cp -a -- ", "denied", ""),
    ("cp -a --remove-destination", "password", ""),
    ("rm --", "denied", ""),
])
def test_sudo_denial_leaves_current_service_running(deployment, denied, rejection, detail):
    original_dropin = denied != "rm --"
    if not original_dropin:
        deployment.dropin.unlink()
    result = deployment.run(denied_sudo=denied, sudo_rejection=rejection, sudo_detail=detail)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Noninteractive sudo" in result.stderr
    assert deployment.events() == ["venv", "install"]
    deployment.assert_restored(dropin=original_dropin)


@pytest.mark.parametrize("rejection", ["denied", "password"])
def test_manual_rollback_checks_permissions_before_stopping_service(deployment, rejection):
    d = deployment
    result = d.run()
    assert result.returncode == 0, result.stdout + result.stderr
    release = d.physical.resolve().parent
    events = d.events()
    result = d.run(
        "--rollback", release.name, denied_sudo="systemctl stop ai-gateway", sudo_rejection=rejection,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Noninteractive sudo" in result.stderr
    assert d.events() == events
    assert (d.state / "active").exists()
    assert not (d.checkout / ".deploy/pending").is_symlink()
    assert d.git(d.checkout, "rev-parse", "HEAD") == d.target


@pytest.mark.parametrize("failure", ["start", "health", "version", "running"])
def test_failed_cutover_restores_previous_release(deployment, failure):
    result = deployment.run(failure=failure)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Previous release restored and verified" in result.stdout
    assert deployment.events().count("stop") == 2
    assert deployment.events().count("start") == 2
    deployment.assert_restored()


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("bad_baseline", ["missing", "unavailable"])
def test_rollback_without_previous_version_reports_unverified(deployment, manual, bad_baseline):
    d = deployment
    if manual:
        result = d.run(bad_baseline=bad_baseline)
        assert result.returncode == 0, result.stdout + result.stderr
        release = d.physical.resolve().parent
        assert not (release / "previous/version.json").exists()
        result = d.run("--rollback", release.name, bad_baseline=bad_baseline)
    else:
        result = d.run(failure="start", bad_baseline=bad_baseline)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "Rollback version unverified" in result.stderr
    assert "restored and verified" not in result.stdout
    assert d.events().count("stop") == 2
    assert d.events().count("start") == 2
    d.assert_restored()


def test_failed_rollback_blocks_deploy_until_manual_recovery(deployment):
    result = deployment.run(failure="rollback")
    assert result.returncode == 2
    assert "rollback failed" in result.stderr
    pending = deployment.checkout / ".deploy/pending"
    release = pending.resolve().name
    assert pending.is_symlink()
    result = deployment.run()
    assert "needs recovery" in result.stderr
    result = deployment.run("--rollback", release)
    assert result.returncode == 0, result.stdout + result.stderr
    deployment.assert_restored()


def test_refuses_wrong_commit_dirty_tree_and_concurrent_deploy(deployment):
    d = deployment
    assert "Expected COMMIT_SHA" in d.run(sha=d.old).stderr
    (d.checkout / "app.py").write_text("local tracked edit")
    assert "Tracked working tree is dirty" in d.run().stderr
    d.git(d.checkout, "restore", "app.py")
    with (d.checkout / ".deploy/lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "Another deployment" in d.run().stderr
    assert d.events() == []
    d.assert_restored()


def test_refuses_to_overwrite_ignored_local_file(deployment):
    d = deployment
    (d.checkout / "local.py").write_text("local configuration")
    (d.remote / "local.py").write_text("new tracked file")
    d.git(d.remote, "add", "-f", "local.py")
    d.target = d.commit("path collision")
    result = d.run()
    assert result.returncode != 0, result.stdout + result.stderr
    assert "overwrite" in result.stderr
    assert (d.checkout / "local.py").read_text() == "local configuration"
    assert d.events() == []
    d.assert_restored()
