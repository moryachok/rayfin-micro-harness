"""Run one command with RAYFIN_TOKEN set to a short-lived Fabric API token.

The token comes from the Azure Identity SDK (the agent's managed identity when
hosted, your Azure CLI sign-in locally). It is placed only in the child
process's environment and is never printed or written to disk.

Usage: python with_fabric_token.py -- rayfin up --workspace-id <id> --yes
"""

import os
import subprocess
import sys

from azure.identity import DefaultAzureCredential

FABRIC_SCOPE = "https://api.fabric.microsoft.com/.default"


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        print("usage: with_fabric_token.py -- <command> [args...]", file=sys.stderr)
        return 2
    try:
        token = DefaultAzureCredential().get_token(FABRIC_SCOPE).token
    except Exception as exc:
        print(f"Could not get a Fabric API token: {type(exc).__name__}", file=sys.stderr)
        return 1
    return subprocess.run(args, env={**os.environ, "RAYFIN_TOKEN": token}).returncode


if __name__ == "__main__":
    sys.exit(main())
