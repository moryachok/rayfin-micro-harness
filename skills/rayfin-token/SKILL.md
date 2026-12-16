---
name: rayfin-token
description: Obtain a Fabric API token for the Rayfin CLI from the agent's managed identity (Azure Identity SDK) and pass it through RAYFIN_TOKEN to deploy a Rayfin app with rayfin up.
---

# Rayfin token

Use this skill whenever a `rayfin` command needs to sign in, for example `rayfin up`. Do **not** run `rayfin login`: there is no browser or user in this container. Instead, the agent's own managed identity gets a token for the Fabric API, and Rayfin uses it through the `RAYFIN_TOKEN` environment variable.

The default target workspace ID is in the `FABRIC_WORKSPACE_ID` environment variable. Use it when the user doesn't name a workspace, and confirm the resolved workspace name with the user before a real deploy. The agent identity must be a **Contributor** on any workspace it deploys to; a workspace admin grants that role.

## How the token works

1. The [Azure Identity SDK](https://learn.microsoft.com/python/api/overview/azure/identity-readme) (`DefaultAzureCredential`) requests a short-lived token for the scope `https://api.fabric.microsoft.com/.default`. When hosted, this is the agent's managed identity.
2. The token is passed to Rayfin through `RAYFIN_TOKEN` for **that one process only**. Rayfin uses an ambient `RAYFIN_TOKEN` as-is and skips its own MSAL sign-in.
3. The token is never printed, logged, echoed, written to a file, or exported into the shell. Do not run `echo $RAYFIN_TOKEN`, `env`, or `export RAYFIN_TOKEN=...`.

Both steps are wrapped in `scripts/with_fabric_token.py` (in this skill's folder, `/app/skills/rayfin-token/scripts/` in the container). Run commands through it:

```bash
python /app/skills/rayfin-token/scripts/with_fabric_token.py -- rayfin <command> [args...]
```

Use the system `python` (it has `azure-identity`). If you need the token in your own Python code instead, call `DefaultAzureCredential().get_token("https://api.fabric.microsoft.com/.default").token` and pass it only in the `env` of a `subprocess.run` call.

## Deploy a Rayfin app with `rayfin up`

Run these from the Rayfin project folder (the one that contains `rayfin/rayfin.yml`). `WS` is the target workspace ID (default: `$FABRIC_WORKSPACE_ID`); `NAME` is the item display name (`--item-name`, or the project ID in `rayfin/rayfin.yml` when omitted).

1. **Dry run to confirm the target.** This validates local inputs and resolves the workspace without changing anything:
   ```bash
   python /app/skills/rayfin-token/scripts/with_fabric_token.py -- \
     rayfin up --workspace-id "$WS" --item-name "$NAME" --dry-run --yes --output plain
   ```
   Check that the workspace it resolved is the one the user asked for.
2. **Check the workspace.** Confirm it has a capacity and doesn't already contain an item with the same name:
   ```bash
   python /app/skills/rayfin-token/scripts/check_workspace.py --workspace-id "$WS" --item-name "$NAME"
   ```
   Exit code `0` means ready. With exit code `1`, stop and tell the user: either the workspace has no capacity (offer `--capacity-id`), or an item with that name exists (ask whether to update it or pick another `--item-name`).
3. **Deploy:**
   ```bash
   python /app/skills/rayfin-token/scripts/with_fabric_token.py -- \
     rayfin up --workspace-id "$WS" --item-name "$NAME" --yes --output plain
   ```
   Never pass `--force` or `--allow-takeover` unless the user explicitly asks for it.
4. **Verify the new item in Fabric** by running the check again; `matchingItems` should now list the item:
   ```bash
   python /app/skills/rayfin-token/scripts/check_workspace.py --workspace-id "$WS" --item-name "$NAME"
   ```
   Report the item ID and type to the user.

## Troubleshooting

| Symptom | Meaning |
|---------|---------|
| `Could not get a Fabric API token` | No managed identity or Azure sign-in is available in this environment. |
| HTTP 401 from the Fabric API | The Fabric tenant may not allow service principals to call Fabric APIs, or the token audience is wrong. |
| HTTP 403 / workspace not found | The agent identity has no role on that workspace. Ask a workspace admin to add it as Contributor. |
| Rayfin reports an audience mismatch | That command needs a token for a different resource. Run it without the wrapper and tell the user it needs a different token audience. |

`az` is also installed. As an alternative for Azure CLI work, sign in with `az login --identity --allow-no-subscriptions --output none`; still never print tokens.
