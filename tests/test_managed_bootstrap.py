import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCKER_PROBE = """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if args[0] != "docker":
    os.execvp(args[0], args)
if args[1] in {"stop", "start"}:
    from pathlib import Path
    with (Path(os.environ["TEST_RUNTIME"]).parent / "container-actions").open("a") as actions:
        print(args[1], file=actions)
    sys.exit(0)
assert args[:4] == ["docker", "exec", "-i", "select-ai-analyzer"]
body = sys.stdin.read()
if args[4] == "python":
    if args[5] == "-c":
        assert json.loads(body)["ADB_ADMIN_PASSWORD"] == "synthetic-db-admin"
        print("APP_AGENT")
    elif args[5].endswith("load_demo_data.py"):
        assert args[6:] == ["--schemas", "SH_DEMO", "--admin-password-stdin"]
        assert body == "synthetic-db-admin"
    else:
        assert args[5].endswith("check_deployed_demos.py")
        assert json.loads(body) == {"token": "synthetic-token", "schemas": ["SH_DEMO"]}
    sys.exit(0)

assert args[4] == "curl" and args[5] == "--disable"
path = args[-1].removeprefix("http://127.0.0.1:8012/api")
if path == "/auth/login":
    assert json.loads(body) == {"username": "viewer", "password": "synthetic-login"}
    if "ABORT_BOOTSTRAP" in os.environ:
        import signal
        os.kill(int(os.environ["BOOTSTRAP_PID"]), signal.SIGTERM)
    result = {"access_token": "synthetic-token"} if "FAIL_LOGIN" not in os.environ else {}
elif path == "/setup/save-db-runtime":
    from pathlib import Path
    runtime_config = Path(os.environ["TEST_RUNTIME"]) / "data/runtime/db_connection.json"
    runtime_config.parent.mkdir(mode=0o700)
    runtime_config.write_text(body)
    result = {}
elif path == "/setup/test-oci":
    assert json.loads(body)["user"] == "ocid1.user.oc1..runtime"
    assert json.loads(body)["key_file"] == "/app/apps/backend/keys/key.pem"
    result = {}
else:
    result = {"/setup/check": {"completed": True}, "/setup/list-wallet-dsns": {"selected_dsn": "synthetic_dsn"}}.get(path, {})
print(json.dumps(result))
print("200", end="")
"""


class ViewerStartupTests(unittest.TestCase):
    def test_viewer_is_configured_before_readiness(self):
        self.check_viewer_startup(fail_sshd=False)

    def test_invalid_sshd_configuration_prevents_readiness(self):
        self.check_viewer_startup(fail_sshd=True)

    def check_viewer_startup(self, *, fail_sshd):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cidr = "198.51.100.10/32"
            key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIG4ObRwE0Fz+Iojxt+RCQkXGwJcWK6l5Qb3eRTDI+qJK"
            revision = "0" * 40
            for folder in ("etc/ssh", "etc/systemd/system", "etc/tmpfiles.d", "home/opc", "dev"):
                (root / folder).mkdir(parents=True)
            console = root / "dev/ttyS0"
            stub = root / "probe"
            stub.write_text("""#!/bin/bash
set -eu
name=${0##*/}
printf '%s %s\n' "$name" "$*" >>"$PROBE_ROOT/commands"
case "$name" in
  install) shift 7; mkdir -p -- "$@" ;;
  git) if [[ "${*: -2}" == "rev-parse HEAD" ]]; then printf '%040d\n' 0; fi ;;
  sshd)
    if [[ "$1" == -T ]]; then
      printf 'hostkey %s/probe\n' "$PROBE_ROOT"
    else
      exit "${FAIL_SSHD:-0}"
    fi ;;
  ssh-keygen) printf '%s\n' "$SYNTHETIC_KEY" ;;
esac
""")
            stub.chmod(0o700)
            (root / "opt/cloudtechnext/select-ai-analyzer/scripts").mkdir(parents=True)
            (root / "opt/cloudtechnext/select-ai-analyzer/scripts/build_deploy_image.sh").touch()
            for name in ("dnf", "systemctl", "usermod", "firewall-cmd", "useradd", "install",
                         "chown", "restorecon", "sshd", "git", "docker", "curl", "ssh-keygen"):
                (root / name).symlink_to(stub)

            script = (ROOT / "terraform/templatefile/user_data.sh").read_text()
            for name, value in {
                "source_repo_url": "https://example.invalid/select-ai-analyzer.git",
                "viewer_ssh_cidr": cidr,
                "viewer_ssh_public_key": key,
                "executor_ssh_cidr": "192.0.2.10/32",
                "source_commit_sha": revision,
            }.items():
                script = script.replace("${" + name + "}", value)
            for path in ("/home/", "/etc/", "/opt/", "/dev/ttyS0", "/var/local"):
                script = script.replace(path, f"{root}{path}")
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "PROBE_ROOT": str(root), "SYNTHETIC_KEY": key}
            env["FAIL_SSHD"] = str(int(fail_sshd))
            result = subprocess.run(["bash"], input=script, text=True, capture_output=True, cwd=root, env=env, timeout=10)
            self.assertEqual(result.returncode, int(fail_sshd), result.stderr)
            self.assertEqual(console.exists(), not fail_sshd)
            self.assertEqual((root / "var/local/userdata.done").exists(), not fail_sshd)
            authorized_keys = root / "home/analyzer-view/.ssh/authorized_keys"
            self.assertEqual(authorized_keys.read_text(), f'from="{cidr}",restrict,port-forwarding {key}\n')
            self.assertEqual(authorized_keys.stat().st_mode & 0o777, 0o600)
            config = (root / "etc/ssh/sshd_config").read_text()
            self.assertIn("Match User analyzer-view", config)
            self.assertIn("AllowTcpForwarding local", config)
            self.assertIn("PermitOpen 127.0.0.1:8080", config)
            log = (root / "commands").read_text()
            self.assertIn("useradd --create-home --shell /bin/bash analyzer-view", log)
            for source in (cidr, "192.0.2.10/32"):
                self.assertIn(f"source address={source} service name=ssh accept", log)
            self.assertEqual("systemctl reload sshd" in log, not fail_sshd)
            if not fail_sshd:
                self.assertIn("CTN_ANALYZER_HOST_KEY", console.read_text())


class ManagedBootstrapTests(unittest.TestCase):
    def test_installation_checks_login_and_only_sales_history(self):
        self.check_bootstrap(fail_login=False)

    def test_health_and_http_success_without_a_token_fail(self):
        self.check_bootstrap(fail_login=True)

    def test_failed_login_restores_previous_runtime_files_and_modes(self):
        self.check_bootstrap(fail_login=True, previous_runtime=True)

    def test_abort_restores_previous_runtime_files_and_modes(self):
        self.check_bootstrap(fail_login=False, previous_runtime=True, abort=True)

    def test_completed_installation_is_preserved_without_rerunning_setup(self):
        self.check_bootstrap(fail_login=False, previous_runtime=True, completed=True)

    def test_cleanup_failure_retries_without_reinstalling_or_uploading(self):
        self.check_bootstrap(fail_login=False, previous_runtime=True, fail_cleanup=True)

    def check_bootstrap(self, *, fail_login, previous_runtime=False, abort=False, completed=False, fail_cleanup=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox, runtime, staging = (root / name for name in ("inbox", "runtime", "local"))
            inbox.mkdir(mode=0o700)
            (runtime / "keys").mkdir(mode=0o700, parents=True)
            (runtime / "wallet").mkdir(mode=0o700)
            (runtime / "data").mkdir(mode=0o700)
            (runtime / "logs").mkdir(mode=0o700)
            if previous_runtime:
                for relative in ("keys/key.pem", "wallet/tnsnames.ora", "wallet/other.ora", "data/state"):
                    path = runtime / relative
                    path.write_text("previous synthetic file")
                    path.chmod(0o400)
            def runtime_snapshot():
                return {
                    path.relative_to(runtime): (path.stat().st_mode & 0o777, path.read_bytes() if path.is_file() else None)
                    for path in runtime.rglob("*")
                }
            before = runtime_snapshot()
            if completed:
                staging.mkdir()
                (staging / "select-ai-analyzer-setup.done").touch()
            wallet = io.BytesIO()
            with zipfile.ZipFile(wallet, "w") as archive:
                archive.writestr("tnsnames.ora", "synthetic wallet fixture")
            payload = {
                "oci_identity": {"user": "ocid1.user.oc1..runtime", "fingerprint": "synthetic",
                                 "tenancy": "ocid1.tenancy.oc1..synthetic"},
                "key": "synthetic-runtime-key", "wallet_b64": base64.b64encode(wallet.getvalue()).decode(),
                "region": "us-ashburn-1", "compartment_id": "synthetic", "namespace": "synthetic",
                "bucket_name": "synthetic",
                "inputs": {
                    "ADB_ADMIN_PASSWORD": "synthetic-db-admin", "ADB_WALLET_PASSWORD": "synthetic-wallet-pass",
                    "APP_AGENT_PASSWORD": "synthetic-agent", "APPLICATION_USERNAME": "viewer",
                    "APPLICATION_PASSWORD": "synthetic-login", "DEMO_SCHEMAS": "SH_DEMO",
                    "GENERATIVE_MODEL": "synthetic",
                },
            }
            payload_path = inbox / "payload.json"
            payload_path.write_text(json.dumps(payload))
            payload_path.chmod(0o600)
            fake_sudo = root / "sudo"
            fake_sudo.write_text(DOCKER_PROBE)
            fake_sudo.chmod(0o700)
            script = (ROOT / "terraform/templatefile/configure_app.sh").read_text()
            script = (
                script.replace("/home/opc/ctn-bootstrap", str(inbox))
                .replace("/opt/cloudtechnext/select-ai-analyzer-runtime", str(runtime))
                .replace("/var/local", str(staging))
                .replace("/home/opc/startup_info.txt", str(root / "startup_info.txt"))
                .replace('sudo mkdir', 'mkdir').replace('sudo rm', 'rm').replace('sudo touch', 'touch')
            )
            script = "\n".join(line for line in script.splitlines() if "chown " not in line)
            script = "export BOOTSTRAP_PID=$$\n" + script
            environment = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "TEST_RUNTIME": str(runtime)}
            if fail_login:
                environment["FAIL_LOGIN"] = "1"
            if abort:
                environment["ABORT_BOOTSTRAP"] = "1"
            if fail_cleanup:
                fake_rm = root / "rm"
                fake_rm.write_text(
                    '#!/bin/bash\n'
                    'if [ "${FAIL_CLEANUP:-}" = 1 ]; then\n'
                    '  for path in "$@"; do\n'
                    '    case "$path" in */.bootstrap.*) exit 1 ;; esac\n'
                    '  done\n'
                    'fi\n'
                    'exec /bin/rm "$@"\n'
                )
                fake_rm.chmod(0o700)
                environment["FAIL_CLEANUP"] = "1"
            result = subprocess.run(["bash"], input=script, text=True, capture_output=True, env=environment, timeout=30)
            if fail_cleanup:
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertFalse(payload_path.exists())
                self.assertEqual(json.loads((inbox / "status.json").read_text()), {"state": "cleanup_pending"})
                self.assertTrue((staging / "select-ai-analyzer-setup.done").is_file())
                self.assertEqual(len(list(runtime.glob(".bootstrap.*"))), 1)
                committed = {
                    path: value for path, value in runtime_snapshot().items()
                    if not path.parts[0].startswith(".bootstrap.")
                }
                summary_before_retry = (inbox / "automation-summary.json").read_bytes()
                del environment["FAIL_CLEANUP"]
                result = subprocess.run(["bash"], input=script, text=True, capture_output=True, env=environment, timeout=30)
                self.assertEqual(runtime_snapshot(), committed)
                self.assertEqual((inbox / "automation-summary.json").read_bytes(), summary_before_retry)
                self.assertFalse((root / "container-actions").exists())
            self.assertEqual(result.returncode, 143 if abort else int(fail_login), result.stderr)
            self.assertFalse(payload_path.exists())
            status = json.loads((inbox / "status.json").read_text())
            failed = fail_login or abort
            self.assertEqual(status, {"state": "failed" if failed else "succeeded"})
            self.assertEqual((staging / "select-ai-analyzer-setup.done").exists(), not failed)
            self.assertEqual((inbox / "status.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(inbox.stat().st_mode & 0o777, 0o700)
            evidence = result.stdout + result.stderr + "".join(p.read_text() for p in inbox.iterdir())
            for secret in ("synthetic-db-admin", "synthetic-token", "synthetic-runtime-key", "synthetic-login",
                           "synthetic wallet fixture", "synthetic-wallet-pass", "synthetic-agent"):
                self.assertNotIn(secret, evidence)
            if failed:
                if fail_login:
                    self.assertIn("login did not return an access token", result.stderr)
                self.assertEqual(runtime_snapshot(), before)
                self.assertEqual({p.name for p in inbox.iterdir()}, {"status.json"})
                self.assertEqual((root / "container-actions").read_text().splitlines(), ["stop", "start"])
            elif completed:
                self.assertEqual(runtime_snapshot(), before)
                self.assertEqual({p.name for p in inbox.iterdir()}, {"status.json"})
                self.assertFalse((root / "container-actions").exists())
            else:
                for path in (runtime / "keys/key.pem", runtime / "wallet/tnsnames.ora"):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                for path in (runtime / "keys", runtime / "wallet"):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                installed_files = {
                    Path("keys/key.pem"), Path("wallet/tnsnames.ora"), Path("data/runtime"),
                    Path("data/runtime/db_connection.json"),
                }
                after = runtime_snapshot()
                self.assertTrue(installed_files <= after.keys())
                self.assertEqual(set(after) - set(before), installed_files - before.keys())
                summary = json.loads((inbox / "automation-summary.json").read_text())
                self.assertTrue(summary["login_verified"])
                self.assertEqual(summary["verified_demo_queries"], ["SH_DEMO"])


class ImageBuildTests(unittest.TestCase):
    def test_git_archive_excludes_dirty_and_untracked_files_and_requires_exact_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            build = root / "scripts/build_deploy_image.sh"
            shutil.copyfile(ROOT / "scripts/build_deploy_image.sh", build)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

            git("init", "-q")
            (root / "Dockerfile").write_text("FROM scratch\n")
            git("add", "Dockerfile")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic revision")
            revision = git("rev-parse", "HEAD")
            (root / "Dockerfile").write_text("synthetic-dirty-marker\n")
            (root / "private-fixture").write_text("synthetic-untracked-marker\n")
            docker = root / "docker"
            docker.write_text(
                '#!/bin/bash\nset -euo pipefail\nprintf "%s\\n" "$@" >"$BUILD_ARGS"\n'
                'tar -xf - -C "$BUILD_CONTEXT"\n'
            )
            docker.chmod(0o700)
            args = root / "args"
            context = root / "context"
            context.mkdir()
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "BUILD_ARGS": str(args), "BUILD_CONTEXT": str(context)}
            command = ["bash", str(build), revision, "analyzer:fixture"]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(context.iterdir()), [context / "Dockerfile"])
            self.assertEqual((context / "Dockerfile").read_text(), "FROM scratch\n")
            self.assertIn("linux/amd64", args.read_text().splitlines())
            self.assertIn(f"org.opencontainers.image.revision={revision}", args.read_text().splitlines())
            args.unlink()
            command[-2] = "0" * 40
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(args.exists())
