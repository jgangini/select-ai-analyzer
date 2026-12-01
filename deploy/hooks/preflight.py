"""Validate the separate operator and runtime inputs before provisioning."""

from post_apply import preflight


if __name__ == "__main__":
    raise SystemExit(preflight())
