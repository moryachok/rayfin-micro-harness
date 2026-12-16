---
name: rayfin-fabric
description: Build Rayfin apps with the Rayfin CLI and manage or deploy Microsoft Fabric items with the Fabric CLI (fab) and fabric-cicd.
---

# Rayfin and Fabric tooling

Use this skill when the user asks to create, run, package, or deploy a Rayfin app, or to inspect or deploy Microsoft Fabric workspace items.

## Installed tools

| Tool | Command | Use for |
|------|---------|---------|
| Rayfin CLI | `rayfin` | `rayfin init`, `rayfin up`, `rayfin connector`, `rayfin functions`, `rayfin secret`, `rayfin docs` |
| Fabric CLI | `fab` | Browse and manage workspaces and items (`fab ls`, `fab get`, `fab import`, `fab export`) |
| fabric-cicd | `python -c "import fabric_cicd"` | Publish a Git-format workspace folder to a Fabric workspace from a Python script |
| Azure CLI | `az` | Azure resource and token work; sign in with `az login --identity --allow-no-subscriptions` |

Node.js 22, npm, Python 3.13, pip, and git are also available.

## Instructions

- Run `rayfin <command> --help` or `fab <command> --help` before using an unfamiliar command.
- Pass `--yes` and `--output plain` (or `--json`) to `rayfin` so commands never wait for interactive prompts.
- Work inside the session workspace (the current working directory); it persists for the session.
- Authentication: for any `rayfin` command that needs to sign in (such as `rayfin up`), follow the `rayfin-token` skill instead of `rayfin login`. fabric-cicd's `DefaultAzureCredential` uses the agent's managed identity automatically. If a command still fails with an auth error, tell the user what is needed instead of retrying in a loop.
- For fabric-cicd, write a short Python script that builds a `FabricWorkspace(workspace_id=..., repository_directory=..., item_type_in_scope=[...])` and calls `publish_all_items(...)`. Confirm the target workspace with the user before publishing.
- Never print secrets or tokens in responses.
