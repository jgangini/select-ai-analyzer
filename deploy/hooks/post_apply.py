from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

import oci
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from oci.core.models import CaptureConsoleHistoryDetails, CreateInstanceConsoleConnectionDetails

INBOX = "/home/opc/ctn-bootstrap"
BOOT_TIMEOUT_SECONDS = 1350
BOOTSTRAP_TIMEOUT_SECONDS = 1620
# Leave time before the worker's 3600-second limit for pinned SFTP and OCI cleanup.
HOOK_WORK_TIMEOUT_SECONDS = 3520
HOST_MARKER = re.compile(rb"(?m)^CTN_ANALYZER_HOST_KEY ([A-Za-z0-9+/=]{40,4096})[ \t\r]*$")
SECRET_FIELDS = {
    "ADB_ADMIN_PASSWORD": "autonomous_database_admin_password",
    "ADB_WALLET_PASSWORD": "autonomous_database_wallet_password",
    "APPLICATION_PASSWORD": "autonomous_database_developer_password",
}


class BootstrapError(RuntimeError):
    pass


def root_resource(state, kind, name):
    matches = [
        resource["instances"][0]["attributes"]
        for resource in state["resources"]
        if resource.get("mode") == "managed" and not resource.get("module")
        and resource.get("type") == kind and resource.get("name") == name
        and len(resource.get("instances", [])) == 1
    ]
    if len(matches) != 1:
        raise BootstrapError("The deployment state did not identify a unique VM and SSH key.")
    return matches[0]


def deployment_vm(client, context):
    outputs = context["terraform_outputs"]
    stacks = oci.pagination.list_call_get_all_results(
        client.list_stacks, compartment_id=context["compartment"]["id"], lifecycle_state="ACTIVE"
    ).data
    expected = {"project": "cloudtechnext-launchpad", "catalog_item": "select-ai-analyzer",
                "deployment": context["deployment_id"]}
    matches = [
        stack for stack in stacks
        if all((stack.freeform_tags or {}).get(k) == v for k, v in expected.items())
    ]
    if len(matches) != 1:
        raise BootstrapError("Resource Manager did not identify a unique stack for this deployment.")
    state = json.loads(client.get_stack_tf_state(matches[0].id).data.content)
    vm = root_resource(state, "oci_core_instance", "linux_instance")
    key = root_resource(state, "tls_private_key", "instance_ssh")
    host = str(ipaddress.IPv4Address(vm["public_ip"]))
    instance_id = outputs["instance_id"]
    if (not instance_id.startswith("ocid1.instance.") or instance_id != vm["id"]
            or outputs["ssh_host"] != host):
        raise BootstrapError("The Resource Manager state does not match this deployment's VM outputs.")
    return instance_id, host, key["private_key_pem"], key["public_key_openssh"]


def wait_for_state(fetch, identifier, success, pending, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = fetch(identifier).data.lifecycle_state
        if status == success:
            return
        if status not in pending:
            break
        time.sleep(3)
    raise BootstrapError("OCI could not complete the console verification for this VM.")


def host_pins(history):
    pins = []
    for encoded in HOST_MARKER.findall(history):
        try:
            key = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            continue
        pin = base64.b64encode(hashlib.sha256(key).digest()).decode("ascii")
        if pin not in pins:
            pins.append(pin)
    if not pins or len(pins) > 8:
        raise BootstrapError("OCI console did not provide a valid SSH host identity for this VM.")
    return pins


def authenticated_host_pins(client, compartment, instance_id, client_public_key, boot_timeout=BOOT_TIMEOUT_SECONDS):
    connections = oci.pagination.list_call_get_all_results(
        client.list_instance_console_connections, compartment, instance_id=instance_id
    ).data
    existing = next((c for c in connections if c.lifecycle_state in {"ACTIVE", "CREATING"}), None)
    owned_connection = None
    try:
        if existing is None:
            existing = client.create_instance_console_connection(CreateInstanceConsoleConnectionDetails(
                instance_id=instance_id, public_key=client_public_key.strip(),
            )).data
            owned_connection = existing.id
        wait_for_state(client.get_instance_console_connection, existing.id, "ACTIVE", {"CREATING"}, 90)
        deadline = time.monotonic() + boot_timeout
        while time.monotonic() < deadline:
            capture = client.capture_console_history(CaptureConsoleHistoryDetails(
                instance_id=instance_id, display_name="Select AI Analyzer host verification",
            )).data
            try:
                wait_for_state(client.get_console_history, capture.id, "SUCCEEDED", {"REQUESTED", "GETTING-HISTORY"}, 90)
                history = client.get_console_history_content(capture.id, offset=0, length=1024 * 1024).data
                if HOST_MARKER.search(history):
                    return host_pins(history)
            finally:
                with suppress(oci.exceptions.ServiceError):
                    client.delete_console_history(capture.id)
            time.sleep(15)
        raise BootstrapError("Timed out waiting for the VM readiness marker and verified SSH identity.")
    finally:
        if owned_connection:
            with suppress(oci.exceptions.ServiceError):
                client.delete_instance_console_connection(owned_connection)


def transfer(host, key_path, pin, name, payload=None, *, remove=False):
    command = [
        "curl", "--disable", "--silent", "--show-error", "--noproxy", "*", "--proto", "=sftp", "--connect-timeout", "10",
        "--max-time", "30", "--user", "opc:", "--key", str(key_path), "--hostpubsha256", pin,
    ]
    if payload is not None:
        command += [
            "--create-file-mode", "0600", "--upload-file", "-",
            "--quote", f"-rename {INBOX}/{name} {INBOX}/payload.json",
        ]
    if remove:
        command += ["--quote", f"*rm {INBOX}/{name}"]
    command.append(f"sftp://{host}{INBOX}/{name}")
    return subprocess.run(command, input=payload, capture_output=True, timeout=35, check=False)


def status(result):
    if result.returncode != 0:
        return None
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("state") not in {"succeeded", "failed", "cleanup_pending"}:
        raise BootstrapError("The VM returned an invalid bootstrap status.")
    return value["state"]


def provision(host, key_path, pins, payload):
    for pin in pins:
        receipt = transfer(host, key_path, pin, "status.json")
        if receipt.returncode in {0, 78}:
            break
        if receipt.returncode != 60:
            # libcurl builds can report host verification as a protocol failure.
            if receipt.returncode != 79 or b"sha256" not in receipt.stderr.lower():
                raise BootstrapError("Could not connect to the VM with the deployment SSH key.")
    else:
        raise BootstrapError("The SSH host did not match the identity verified through OCI.")
    existing = status(receipt)
    if existing == "succeeded":
        return
    if existing == "failed":
        raise BootstrapError("VM setup already failed; inspect its select-ai-analyzer-bootstrap journal.")
    if existing != "cleanup_pending":
        partial = f"incoming/payload-{secrets.token_hex(16)}.part"
        try:
            if transfer(host, key_path, pin, partial, payload).returncode:
                raise BootstrapError("Verified SFTP could not deliver the private application setup payload.")
        except BaseException:
            # The VM also expires abandoned staging files if the connection cannot be restored.
            with suppress(OSError, subprocess.SubprocessError):
                transfer(host, key_path, pin, partial, remove=True)
            raise
    deadline = time.monotonic() + BOOTSTRAP_TIMEOUT_SECONDS
    cleanup_pending = existing == "cleanup_pending"
    while time.monotonic() < deadline:
        receipt = transfer(host, key_path, pin, "status.json")
        state = status(receipt)
        if state == "succeeded":
            return
        if state == "failed":
            raise BootstrapError("VM setup failed; inspect its select-ai-analyzer-bootstrap journal.")
        cleanup_pending |= state == "cleanup_pending"
        if receipt.returncode not in {0, 7, 28, 78}:
            raise BootstrapError("Could not read application setup status over verified SFTP.")
        time.sleep(5)
    if cleanup_pending:
        raise BootstrapError("Timed out waiting for cleanup of the verified application setup.")
    raise BootstrapError("Timed out waiting for application login and selected demo checks.")


def selected_demo_schemas(inputs):
    if inputs["autonomous_database_mode"] != "new":
        return []
    demos = inputs["select_ai_grant_schemas"].split(",")
    if len(demos) != len(set(demos)) or not set(demos) <= {"SH_DEMO", "FLEXCUBE_DEMO"}:
        raise BootstrapError("The requested demo schemas are invalid.")
    return demos


def bootstrap_payload(context, private_inputs, runtime_identity, runtime_key, wallet):
    inputs = context["inputs"]
    outputs = context["terraform_outputs"]
    return json.dumps({
        "oci_identity": runtime_identity,
        "key": runtime_key,
        "wallet_b64": base64.b64encode(wallet).decode("ascii"),
        "region": context["region"],
        "compartment_id": context["compartment"]["id"],
        "namespace": outputs["objectstorage_namespace"],
        "bucket_name": outputs["bucket_name"],
        "inputs": {
            **{target: private_inputs[source] for target, source in SECRET_FIELDS.items()},
            "APP_AGENT_PASSWORD": f"Aa1{secrets.token_hex(11)}",
            "APPLICATION_USERNAME": inputs["application_username"],
            "DEMO_SCHEMAS": ",".join(selected_demo_schemas(inputs)),
            "GENERATIVE_MODEL": inputs["select_ai_model"],
        },
    }, separators=(",", ":")).encode("utf-8")


def private_bytes(path, max_size=2 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077 or metadata.st_size > max_size):
            raise BootstrapError("Bootstrap files must be private regular files owned by the executor.")
        data = stream.read(max_size + 1)
        if len(data) > max_size:
            raise BootstrapError("A bootstrap file exceeds the allowed size.")
        return data


def rsa_key_fingerprint(private_key):
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.md5(public_key, usedforsecurity=False).digest().hex(":")


def runtime_signing_identity(environment, operator):
    try:
        identity_source = private_bytes(environment["DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY"], 8192)
        key = private_bytes(environment["DEPLOY_STUDIO_RUNTIME_OCI_KEY"], 16384)
    except KeyError:
        raise BootstrapError("The executor must supply a protected, dedicated runtime OCI identity and key.") from None
    identity = json.loads(identity_source)
    if not isinstance(identity, dict) or set(identity) != {"user", "tenancy", "fingerprint"}:
        raise BootstrapError("The runtime OCI identity must declare its user, tenancy and fingerprint.")
    if (not isinstance(identity["user"], str) or not identity["user"].startswith("ocid1.user.")
            or identity["user"] == operator["user"] or identity["tenancy"] != operator["tenancy"]):
        raise BootstrapError("Use a dedicated runtime OCI user in the deployment tenancy.")
    try:
        private_key = serialization.load_pem_private_key(key, password=None)
    except (ValueError, TypeError):
        raise BootstrapError("The runtime OCI key must be an unencrypted RSA PEM in the protected channel.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size < 2048:
        raise BootstrapError("The runtime OCI key must be RSA with at least 2048 bits.")
    fingerprint = rsa_key_fingerprint(private_key)
    if fingerprint == operator["fingerprint"].lower() or identity["fingerprint"] != fingerprint:
        raise BootstrapError("The runtime key must match its own fingerprint and differ from the operator key.")
    return identity, key.decode("ascii")


def load_identities(environment):
    config_path = environment["DEPLOY_STUDIO_OCI_CONFIG"]
    key_path = environment["DEPLOY_STUDIO_OCI_KEY"]
    # The SDK consumes these executor-only files to authenticate Resource Manager and Compute.
    private_bytes(config_path, 8192)
    pem = private_bytes(key_path, 16384)
    operator = oci.config.from_file(config_path)
    operator["key_file"] = key_path
    passphrase = operator.get("pass_phrase")
    try:
        private_key = serialization.load_pem_private_key(pem, password=passphrase.encode() if passphrase else None)
    except (ValueError, TypeError):
        raise BootstrapError("The executor could not open the operator key.") from None
    if not isinstance(private_key, rsa.RSAPrivateKey) or rsa_key_fingerprint(private_key) != operator["fingerprint"].lower():
        raise BootstrapError("The operator key must match its configured OCI fingerprint.")
    return operator, *runtime_signing_identity(environment, operator)


def run(environment):
    config, identity, runtime_key = load_identities(environment)
    context = json.loads(private_bytes(environment["DEPLOY_STUDIO_CONTEXT"]))
    private_inputs = json.loads(private_bytes(environment["DEPLOY_STUDIO_SECRETS"]))["inputs"]
    wallet = private_bytes(environment["DEPLOY_STUDIO_ADB_WALLET"], 1024 * 1024)
    config["region"] = context["region"]
    payload = bootstrap_payload(context, private_inputs, identity, runtime_key, wallet)
    client_options = {"timeout": (5, 10), "retry_strategy": oci.retry.NoneRetryStrategy()}
    instance_id, host, client_key, public_key = deployment_vm(
        oci.resource_manager.ResourceManagerClient(config, **client_options), context,
    )
    pins = authenticated_host_pins(
        oci.core.ComputeClient(config, **client_options), context["compartment"]["id"], instance_id, public_key,
    )
    with tempfile.TemporaryDirectory(prefix="analyzer-sftp-") as directory:
        client_key_path = Path(directory) / "identity.pem"
        client_key_path.write_text(client_key, encoding="ascii")
        client_key_path.chmod(0o600)
        provision(host, client_key_path, pins, payload)
    return selected_demo_schemas(context["inputs"])


def preflight():
    try:
        load_identities(os.environ)
    except BootstrapError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError, oci.exceptions.InvalidConfig):
        print("The protected bootstrap identities could not be read.", file=sys.stderr)
        return 1
    print("Protected operator and runtime identity inputs validated.")
    return 0


def main():
    if sys.argv[1:] == ["--preflight"]:
        return preflight()
    output = Path(os.environ["DEPLOY_STUDIO_OUTPUT"])
    try:
        demos = run(os.environ)
        level, message, exit_code = "success", "Select AI Analyzer setup and application login verified.", 0
        if demos:
            message += f" Select AI demo queries and starter questions verified for {', '.join(demos)}."
    except BootstrapError as exc:
        level, message, exit_code = "error", str(exc), 1
    except oci.exceptions.ServiceError as exc:
        level, message, exit_code = "error", f"OCI rejected VM bootstrap access (HTTP {int(exc.status)}). Check Resource Manager and console permissions.", 1
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, oci.exceptions.InvalidConfig):
        level, message, exit_code = "error", "The application bootstrap inputs or verified transport could not be read.", 1
    output.write_text(json.dumps({"events": [{"level": level, "message": message}]}), encoding="utf-8")
    return exit_code


def abort(signum, _frame):
    if signum == signal.SIGALRM:
        raise BootstrapError("The application bootstrap exceeded its execution deadline.")
    raise BootstrapError("The application bootstrap was interrupted.")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, abort)
    signal.signal(signal.SIGALRM, abort)
    signal.alarm(HOOK_WORK_TIMEOUT_SECONDS)
    raise SystemExit(main())
