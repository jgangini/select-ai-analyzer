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
    result = {"access_token": "synthetic-token"} if "FAIL_LOGIN" not in os.environ else {}
elif path == "/setup/test-oci":
    assert json.loads(body)["user"] == "ocid1.user.oc1..runtime"
    assert json.loads(body)["key_file"] == "/app/apps/backend/keys/key.pem"
    result = {}
else:
    result = {"/setup/check": {"completed": True}, "/setup/list-wallet-dsns": {"selected_dsn": "synthetic_dsn"}}.get(path, {})
print(json.dumps(result))
print("200", end="")
"""


class ManagedBootstrapTests(unittest.TestCase):
    def test_installation_checks_login_and_only_sales_history(self):
        self.check_bootstrap(fail_login=False)

    def test_health_and_http_success_without_a_token_fail(self):
        self.check_bootstrap(fail_login=True)

    def check_bootstrap(self, *, fail_login):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox, runtime, staging = (root / name for name in ("inbox", "runtime", "local"))
            inbox.mkdir(mode=0o700)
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
            environment = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}"}
            if fail_login:
                environment["FAIL_LOGIN"] = "1"
            result = subprocess.run(["bash"], input=script, text=True, capture_output=True, env=environment, timeout=30)
            self.assertEqual(result.returncode, int(fail_login), result.stderr)
            self.assertFalse(payload_path.exists())
            status = json.loads((inbox / "status.json").read_text())
            self.assertEqual(status, {"state": "failed" if fail_login else "succeeded"})
            self.assertEqual((staging / "select-ai-analyzer-setup.done").exists(), not fail_login)
            for path in (runtime / "keys/key.pem", runtime / "wallet/tnsnames.ora", inbox / "status.json"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for secret in ("synthetic-db-admin", "synthetic-token", "synthetic-runtime-key", "synthetic-login"):
                self.assertNotIn(secret, result.stdout + result.stderr)
            if fail_login:
                self.assertIn("login did not return an access token", result.stderr)
            else:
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
