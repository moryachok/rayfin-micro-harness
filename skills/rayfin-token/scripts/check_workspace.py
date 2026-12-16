"""Check a Fabric workspace before and after `rayfin up`.

Reports the workspace name, whether it has a capacity, and any items whose
display name matches --item-name. Uses the same Azure Identity token flow as
with_fabric_token.py and never prints the token.

Usage: python check_workspace.py --workspace-id <id> [--item-name <name>]
Exit code: 0 = ready (capacity assigned, no same-named item), 1 = not ready, 2 = error.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

from azure.identity import DefaultAzureCredential

FABRIC_API = "https://api.fabric.microsoft.com/v1"
FABRIC_SCOPE = "https://api.fabric.microsoft.com/.default"


def _get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _items(workspace_id: str, token: str) -> list[dict]:
    items, url = [], f"{FABRIC_API}/workspaces/{workspace_id}/items"
    while url:
        page = _get(url, token)
        items.extend(page.get("value", []))
        token_param = page.get("continuationToken")
        url = (f"{FABRIC_API}/workspaces/{workspace_id}/items?"
               + urllib.parse.urlencode({"continuationToken": token_param})) if token_param else None
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--item-name", help="Display name rayfin up will create or update")
    args = parser.parse_args()

    try:
        token = DefaultAzureCredential().get_token(FABRIC_SCOPE).token
        ws = _get(f"{FABRIC_API}/workspaces/{args.workspace_id}", token)
        matches = []
        if args.item_name:
            matches = [i for i in _items(args.workspace_id, token)
                       if i.get("displayName", "").lower() == args.item_name.lower()]
    except urllib.error.HTTPError as exc:
        print(f"Fabric API error: HTTP {exc.code} {exc.reason}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    has_capacity = bool(ws.get("capacityId"))
    print(json.dumps({
        "workspace": ws.get("displayName"),
        "workspaceId": ws.get("id"),
        "capacityId": ws.get("capacityId"),
        "capacityAssignmentProgress": ws.get("capacityAssignmentProgress"),
        "hasCapacity": has_capacity,
        "itemName": args.item_name,
        "matchingItems": [{"id": i.get("id"), "type": i.get("type"),
                           "displayName": i.get("displayName")} for i in matches],
    }, indent=2))
    return 0 if has_capacity and not matches else 1


if __name__ == "__main__":
    sys.exit(main())
