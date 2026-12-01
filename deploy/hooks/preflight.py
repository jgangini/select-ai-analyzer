"""Validate the network inputs from the Deploy Studio preflight context."""

import ipaddress
import json
import os
import re
from pathlib import Path


CIDR_FIELDS = ("executor_ssh_cidr", "viewer_ssh_cidr")
SSH_KEY_FIELD = "viewer_ssh_public_key"
ED25519_PUBLIC_KEY = re.compile(r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}")


def is_canonical_cidr(value):
    if not isinstance(value, str):
        return False
    try:
        network = ipaddress.IPv4Network(value)
    except ValueError:
        return False
    return 24 <= network.prefixlen <= 32 and str(network) == value


def validate_inputs(inputs):
    events = [
        {"name": field, "status": "failed", "message": "Enter a canonical IPv4 CIDR from /24 to /32."}
        for field in CIDR_FIELDS
        if not is_canonical_cidr(inputs.get(field))
    ]
    key = inputs.get(SSH_KEY_FIELD)
    if not isinstance(key, str) or not ED25519_PUBLIC_KEY.fullmatch(key):
        events.append({
            "name": SSH_KEY_FIELD,
            "status": "failed",
            "message": "Enter an OpenSSH Ed25519 public key without a comment.",
        })
    return events


def main():
    try:
        context = json.loads(Path(os.environ["DEPLOY_STUDIO_CONTEXT"]).read_text(encoding="utf-8"))
        inputs = context.get("inputs") if isinstance(context, dict) else None
    except (KeyError, OSError, ValueError):
        inputs = None

    if isinstance(inputs, dict):
        failures = validate_inputs(inputs)
    else:
        failures = [{
            "name": "SSH access inputs", "status": "failed", "message": "Could not read the deployment inputs.",
        }]
    events = failures or [{
        "name": "SSH access inputs", "status": "passed", "message": "Both SSH CIDRs and the viewer key are valid.",
    }]
    result_path = Path(os.environ["DEPLOY_STUDIO_RESULT"])
    result_path.write_text(json.dumps({"inputs": {}, "events": events}) + "\n", encoding="utf-8")
    result_path.chmod(0o600)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
