import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from deploy.hooks import post_apply


class PostApplyTests(unittest.TestCase):
    def test_cleanup_pending_waits_without_resending_the_payload(self):
        pending = CompletedProcess([], 0, b'{"state":"cleanup_pending"}', b"")
        completed = CompletedProcess([], 0, b'{"state":"succeeded"}', b"")
        with patch.object(post_apply, "transfer", side_effect=[pending, pending, completed]) as transfer:
            with patch.object(post_apply.time, "sleep"):
                post_apply.provision("192.0.2.10", Path("fixture.pem"), ["trusted-pin"], b"synthetic")
        self.assertEqual(transfer.call_args_list, [
            call("192.0.2.10", Path("fixture.pem"), "trusted-pin", "status.json"),
        ] * 3)

    def test_worker_preflight_uses_only_context_and_writes_sanitized_result(self):
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 42 + "/"
        valid = {
            "executor_ssh_cidr": "192.0.2.0/27",
            "viewer_ssh_cidr": "198.51.100.10/32",
            "viewer_ssh_public_key": key,
        }
        cases = [
            ({}, []),
            ({"viewer_ssh_cidr": "198.51.100.10/24"}, ["viewer_ssh_cidr"]),
            ({"executor_ssh_cidr": "192.0.2.10/28"}, ["executor_ssh_cidr"]),
            ({"viewer_ssh_public_key": "SYNTHETIC_INVALID_VALUE"}, ["viewer_ssh_public_key"]),
            ({"viewer_ssh_public_key": None}, ["viewer_ssh_public_key"]),
        ]
        command = [sys.executable, str(Path(post_apply.__file__).with_name("preflight.py"))]
        with tempfile.TemporaryDirectory() as directory:
            context = Path(directory) / "context.json"
            result = Path(directory) / "result.json"
            for mode in ("new", "existing"):
                for overrides, rejected in cases:
                    with self.subTest(mode=mode, rejected=rejected, overrides=overrides):
                        context.write_text(json.dumps({"inputs": {
                            **valid, **overrides, "autonomous_database_mode": mode,
                        }}))
                        completed = subprocess.run(command, env={
                            "DEPLOY_STUDIO_CONTEXT": str(context),
                            "DEPLOY_STUDIO_RESULT": str(result),
                        }, capture_output=True, text=True, timeout=10)
                        self.assertEqual(completed.returncode, int(bool(rejected)), completed.stderr)
                        self.assertEqual((completed.stdout, completed.stderr), ("", ""))
                        raw = result.read_text()
                        payload = json.loads(raw)
                        self.assertEqual(payload["inputs"], {})
                        self.assertEqual(
                            [event["name"] for event in payload["events"] if event["status"] == "failed"],
                            rejected,
                        )
                        self.assertEqual(result.stat().st_mode & 0o777, 0o600)
                        self.assertNotIn("SYNTHETIC_INVALID_VALUE", raw)
                        self.assertNotIn(key, raw)
                        result.unlink()
            context.write_text("{")
            completed = subprocess.run(command, env={
                "DEPLOY_STUDIO_CONTEXT": str(context),
                "DEPLOY_STUDIO_RESULT": str(result),
            }, capture_output=True, text=True, timeout=10)
            self.assertEqual(completed.returncode, 1)
            self.assertEqual(json.loads(result.read_text())["events"][0]["status"], "failed")

    def test_host_identity_and_atomic_sftp_payload(self):
        key = b"synthetic SSH host public key identity"
        marker = b"CTN_ANALYZER_HOST_KEY " + base64.b64encode(key)
        pin = base64.b64encode(hashlib.sha256(key).digest()).decode()
        self.assertEqual(post_apply.host_pins(marker + b"\n" + marker + b"\r\n"), [pin])
        with self.assertRaises(post_apply.BootstrapError):
            post_apply.host_pins(b"no public identity")
        with patch.object(post_apply.subprocess, "run") as run:
            post_apply.transfer("192.0.2.10", Path("synthetic.pem"), pin, "payload.part", b"fixture")
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--hostpubsha256") + 1], pin)
        self.assertEqual(command[command.index("--upload-file") + 1], "-")
        self.assertEqual(command[command.index("--create-file-mode") + 1], "0600")
        self.assertEqual(run.call_args.kwargs["input"], b"fixture")
        self.assertFalse(any("fixture" in arg for arg in command))
        self.assertIn("-rename /home/opc/ctn-bootstrap/payload.part /home/opc/ctn-bootstrap/payload.json", command)

    def test_console_history_response_uses_raw_sdk_bytes_and_cleans_up(self):
        host_key = b"synthetic SSH host public key for console verification"
        history = b"CTN_ANALYZER_HOST_KEY " + base64.b64encode(host_key) + b"\n"
        pin = base64.b64encode(hashlib.sha256(host_key).digest()).decode()
        client = Mock()
        client.create_instance_console_connection.return_value.data.id = "console-fixture"
        client.get_instance_console_connection.return_value.data.lifecycle_state = "ACTIVE"
        client.capture_console_history.return_value.data.id = "history-fixture"
        client.get_console_history.return_value.data.lifecycle_state = "SUCCEEDED"
        def read_history(history_id, *, offset, length):
            self.assertEqual((history_id, offset), ("history-fixture", 0))
            self.assertGreaterEqual(length, 1024 * 1024)
            return SimpleNamespace(data=history)

        client.get_console_history_content.side_effect = read_history

        with patch.object(post_apply.oci.pagination, "list_call_get_all_results", return_value=SimpleNamespace(data=[])):
            pins = post_apply.authenticated_host_pins(client, "compartment-fixture", "instance-fixture", "public-fixture")

        self.assertEqual(pins, [pin])
        client.delete_console_history.assert_called_once_with("history-fixture")
        client.delete_instance_console_connection.assert_called_once_with("console-fixture")

    def test_host_mismatch_cannot_upload(self):
        refusal = CompletedProcess([], 60, b"", b"")
        with patch.object(post_apply, "transfer", return_value=refusal) as transfer:
            with self.assertRaisesRegex(post_apply.BootstrapError, "did not match"):
                post_apply.provision("192.0.2.10", Path("fixture"), ["incorrect"], b"private")
        transfer.assert_called_once_with("192.0.2.10", Path("fixture"), "incorrect", "status.json")

    def test_interrupted_upload_removes_the_attempt_partial_with_the_same_host_pin(self):
        for interruption in (CompletedProcess([], 18, b"", b""), KeyboardInterrupt()):
            with self.subTest(interruption=type(interruption).__name__), tempfile.TemporaryDirectory() as directory:
                remote = Path(directory)
                previous = remote / "payload-previous.part"
                previous.write_bytes(b"previous")

                def transport(command, *, input, **kwargs):
                    self.assertEqual(command[command.index("--hostpubsha256") + 1], "verified")
                    path = remote / command[-1].rsplit("/", 1)[-1]
                    if "--upload-file" in command:
                        path.write_bytes(input[:1])
                        if isinstance(interruption, BaseException):
                            raise interruption
                        return interruption
                    if "--quote" in command:
                        path.unlink()
                        return CompletedProcess([], 78, b"", b"")
                    return CompletedProcess([], 78, b"", b"")

                with patch.object(post_apply.subprocess, "run", side_effect=transport):
                    with self.assertRaises((post_apply.BootstrapError, KeyboardInterrupt)):
                        post_apply.provision("192.0.2.10", Path("fixture"), ["verified"], b"private")
                self.assertEqual(list(remote.iterdir()), [previous])
                self.assertEqual(previous.read_bytes(), b"previous")

    def test_delivers_once_and_waits_for_login_status(self):
        attempts = [
            CompletedProcess([], 60, b"", b""),
            CompletedProcess([], 78, b"", b""),
            CompletedProcess([], 0, b"", b""),
            CompletedProcess([], 0, b'{"state":"succeeded"}', b""),
        ]
        host, key = "192.0.2.10", Path("fixture")
        with (
            patch.object(post_apply, "transfer", side_effect=attempts) as transfer,
            patch.object(post_apply.secrets, "token_hex", return_value="fixture"),
        ):
            post_apply.provision(host, key, ["incorrect", "verified"], b"private")
        self.assertEqual(transfer.call_args_list, [
            call(host, key, "incorrect", "status.json"),
            call(host, key, "verified", "status.json"),
            call(host, key, "verified", "incoming/payload-fixture.part", b"private"),
            call(host, key, "verified", "status.json"),
        ])
        with patch.object(post_apply, "transfer", return_value=attempts[-1]) as transfer:
            post_apply.provision(host, key, ["verified"], b"private")
        transfer.assert_called_once_with(host, key, "verified", "status.json")

    def test_matches_stack_and_vm_to_the_deployment(self):
        instance_id = "ocid1.instance.oc1.ord.fixture"
        context = {
            "deployment_id": "dep_fixture",
            "compartment": {"id": "ocid1.compartment.oc1..fixture"},
            "terraform_outputs": {"instance_id": instance_id, "ssh_host": "192.0.2.10"},
        }
        stack = SimpleNamespace(id="stack-fixture", freeform_tags={
            "project": "cloudtechnext-launchpad", "catalog_item": "select-ai-analyzer", "deployment": "dep_fixture",
        })
        vm = {"id": instance_id, "public_ip": "192.0.2.10"}
        key = {"private_key_pem": "test key", "public_key_openssh": "test public key"}
        state = {"resources": [
            {"mode": "managed", "type": "oci_core_instance", "name": "linux_instance", "instances": [{"attributes": vm}]},
            {"mode": "managed", "type": "tls_private_key", "name": "instance_ssh", "instances": [{"attributes": key}]},
        ]}
        client = Mock()
        client.get_stack_tf_state.return_value.data.content = json.dumps(state).encode()
        with patch.object(post_apply.oci.pagination, "list_call_get_all_results", return_value=SimpleNamespace(data=[stack])):
            self.assertEqual(
                post_apply.deployment_vm(client, context), (instance_id, "192.0.2.10", "test key", "test public key")
            )
            client.get_stack_tf_state.assert_called_once_with("stack-fixture")
            context["terraform_outputs"]["ssh_host"] = "192.0.2.11"
            with self.assertRaisesRegex(post_apply.BootstrapError, "does not match"):
                post_apply.deployment_vm(client, context)

    def test_existing_database_skips_demo_schemas(self):
        context = {
            "region": "us-chicago-1",
            "compartment": {"id": "compartment-fixture"},
            "terraform_outputs": {"objectstorage_namespace": "n", "bucket_name": "bucket-fixture"},
            "inputs": {"autonomous_database_mode": "new", "select_ai_grant_schemas": "SH_DEMO",
                       "application_username": "fixture", "select_ai_model": "model-fixture"},
        }
        passwords = dict.fromkeys(post_apply.SECRET_FIELDS.values(), "synthetic-password")
        identity = {"user": "runtime"}
        created = json.loads(post_apply.bootstrap_payload(context, passwords, identity, "runtime-key", b"synthetic"))
        self.assertEqual(created["oci_identity"], identity)
        self.assertEqual(created["key"], "runtime-key")
        self.assertNotIn("config", created)
        self.assertEqual(created["inputs"]["DEMO_SCHEMAS"], "SH_DEMO")
        self.assertEqual(created["inputs"]["GENERATIVE_MODEL"], "model-fixture")
        self.assertEqual(base64.b64decode(created["wallet_b64"]), b"synthetic")
        context["inputs"]["autonomous_database_mode"] = "existing"
        del context["inputs"]["select_ai_grant_schemas"]
        reused = json.loads(post_apply.bootstrap_payload(context, passwords, identity, "runtime-key", b"synthetic"))
        self.assertEqual(reused["inputs"]["DEMO_SCHEMAS"], "")

    def test_separate_runtime_signer_key_must_match_and_stay_private(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "runtime.pem"
            identity_path = Path(directory) / "identity.json"
            pair = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            key = pair.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption())
            public_der = pair.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            fingerprint = hashlib.md5(public_der, usedforsecurity=False).digest().hex(":")
            identity = {"user": "ocid1.user.oc1..runtime", "tenancy": "ocid1.tenancy.oc1..fixture",
                        "fingerprint": fingerprint}
            operator = {**identity, "user": "ocid1.user.oc1..operator", "fingerprint": "00:" * 15 + "00"}
            key_path.write_bytes(key)
            key_path.chmod(0o600)
            identity_path.write_text(json.dumps(identity))
            identity_path.chmod(0o600)
            environment = {
                "DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY": str(identity_path),
                "DEPLOY_STUDIO_RUNTIME_OCI_KEY": str(key_path),
            }
            self.assertEqual(post_apply.runtime_signing_identity(environment, operator), (identity, key.decode()))
            with self.assertRaisesRegex(post_apply.BootstrapError, "differ from the operator"):
                post_apply.runtime_signing_identity(environment, {**operator, "fingerprint": fingerprint})
            with self.assertRaisesRegex(post_apply.BootstrapError, "dedicated runtime OCI user"):
                post_apply.runtime_signing_identity(environment, {**operator, "user": identity["user"]})
            with self.assertRaisesRegex(post_apply.BootstrapError, "protected, dedicated"):
                post_apply.runtime_signing_identity({}, operator)
            key_path.chmod(0o644)
            with self.assertRaisesRegex(post_apply.BootstrapError, "private regular files"):
                post_apply.runtime_signing_identity(environment, operator)

    def test_direct_identity_check_uses_synthetic_files_without_connecting_to_oci(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_file, operator_file, identity_file, runtime_file = (
                root / name for name in ("operator.conf", "operator.pem", "runtime.json", "runtime.pem")
            )

            def write_key(path):
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                path.write_bytes(key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
                ))
                path.chmod(0o600)
                return post_apply.rsa_key_fingerprint(key)

            operator_pin = write_key(operator_file)
            identity_file.write_text(json.dumps({
                "user": "ocid1.user.oc1..runtime", "tenancy": "ocid1.tenancy.oc1..fixture",
                "fingerprint": write_key(runtime_file),
            }))
            identity_file.chmod(0o600)
            config_file.write_text(
                "[DEFAULT]\nuser=ocid1.user.oc1..operator\ntenancy=ocid1.tenancy.oc1..fixture\n"
                f"region=us-ashburn-1\nfingerprint={operator_pin}\nkey_file={operator_file}\n"
            )
            config_file.chmod(0o600)
            command = [sys.executable, str(Path(post_apply.__file__)), "--preflight"]
            env = {**os.environ, "DEPLOY_STUDIO_OCI_CONFIG": str(config_file), "DEPLOY_STUDIO_OCI_KEY": str(operator_file),
                   "DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY": str(identity_file), "DEPLOY_STUDIO_RUNTIME_OCI_KEY": str(runtime_file)}
            passed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertEqual(passed.stdout, "Protected operator and runtime identity inputs validated.\n")
            env["DEPLOY_STUDIO_RUNTIME_OCI_KEY"] = str(operator_file)
            failed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("differ from the operator", failed.stderr)
            self.assertNotIn(operator_pin, failed.stderr)

    def test_console_retries_readiness_before_issuing_a_host_pin(self):
        key = base64.b64encode(b"synthetic SSH key for boot readiness")
        client = Mock()
        client.create_instance_console_connection.return_value.data.id = "console-fixture"
        capture = client.capture_console_history
        capture.side_effect = [SimpleNamespace(data=SimpleNamespace(id=identifier)) for identifier in ("first", "second")]
        client.get_console_history_content.side_effect = [
            SimpleNamespace(data=b"cloud-init is booting"), SimpleNamespace(data=b"CTN_ANALYZER_HOST_KEY " + key),
        ]
        with (
            patch.object(post_apply.oci.pagination, "list_call_get_all_results", return_value=SimpleNamespace(data=[])),
            patch.object(post_apply, "wait_for_state"),
            patch.object(post_apply.time, "sleep"),
        ):
            self.assertTrue(post_apply.authenticated_host_pins(client, "compartment", "instance", "public-key"))
        self.assertEqual(client.delete_console_history.call_args_list, [call("first"), call("second")])
