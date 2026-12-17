# Rayfin Micro-harness

**A coding agent you can plug in anywhere: the Microsoft Copilot SDK harness and the Rayfin CLI packaged as a Microsoft Foundry hosted agent, so anyone can ask for a Fabric App in plain English and get it live in Fabric, with nothing to install.**

On a customer call I was asked: *can our internal users vibe code Fabric apps straight from Microsoft 365 Copilot or Teams, with no complex setup and no coding agents on their laptops?*

This repo is the answer. It takes a top-notch coding agent harness, adds the Rayfin CLI, and runs it as a pluggable cloud agent. I call this pattern a **Micro-harness**:

- 🧠 **Microsoft Copilot SDK**: the same agent harness behind GitHub Copilot
- ☁️ **Microsoft Foundry hosted agent**: isolated sandbox, managed scale, governance
- 🛠️ **Rayfin CLI**: plan, build, and deploy Microsoft Fabric Apps

Package them together and publish once. A user asks in plain English for a dashboard, and minutes later a live Fabric App is in their Fabric workspace. Users install nothing and set up no skills or MCP servers.

![Architecture: agent clients connect to a Microsoft Foundry hosted agent running the Copilot harness and Rayfin CLI, which builds and deploys to Microsoft Fabric](docs/images/architecture.jpg)

## Contents

- [How it works](#how-it-works)
- [Screenshots](#screenshots)
- [Prerequisites](#prerequisites)
- [Permissions](#permissions)
- [Setup](#setup)
- [Deploy](#deploy)
- [Use the agent](#use-the-agent)
- [Progress in Microsoft 365 Copilot and Teams](#progress-in-microsoft-365-copilot-and-teams)
- [Progress in the Foundry playground](#progress-in-the-foundry-playground)
- [Logs](#logs)
- [Project structure](#project-structure)
- [Limitations](#limitations)

## How it works

The agent is a single container that Foundry runs as a hosted agent. A small Python server speaks three Foundry agent protocols and drives the Copilot SDK harness: **activity** for Microsoft 365 Copilot and Teams, and **invocations** and **responses** for the Foundry playground and API clients. The harness runs the agent loop on a Foundry model and uses its shell to call the Rayfin CLI and the Fabric tools.

```mermaid
flowchart LR
    subgraph Clients["AI clients"]
        M365["Microsoft 365 Copilot"]
        Teams["Microsoft Teams"]
        Playground["Foundry playground"]
    end

    subgraph Foundry["Microsoft Foundry: hosted agent sandbox"]
        Server["Agent server<br/>(activity · invocations · responses)"]
        Harness["Microsoft Copilot SDK harness<br/>(agent loop, skills)"]
        Tools["Shell tools<br/>Rayfin CLI · Fabric CLI · fabric-cicd · Azure CLI"]
        Model[("Foundry model deployment")]
        Toolbox["Foundry toolbox: rayfin-tools<br/>(Work IQ MCP)"]
        Server --> Harness
        Harness --> Tools
        Harness -- "managed identity" --> Model
        Harness -- "MCP + user call ID" --> Toolbox
    end

    WorkIQ["Microsoft 365 via Work IQ<br/>(as the signed-in user)"]
    Toolbox --> WorkIQ

    subgraph Fabric["Microsoft Fabric"]
        Workspace["Workspace"]
        App["Fabric App"]
        Workspace --> App
    end

    Clients --> Server
    Tools -- "rayfin up<br/>(Fabric API token)" --> Workspace
```

The agent never signs in interactively. When it deploys, it gets a short-lived Fabric API token from its own managed identity and passes it to Rayfin for that one command:

```mermaid
sequenceDiagram
    actor User
    participant Client as AI client
    participant Agent as rayfin-hosted-agent
    participant Entra as Microsoft Entra ID
    participant Fabric as Microsoft Fabric

    User->>Client: "Build a robot support dashboard"
    Client->>Agent: Prompt (responses / invocations)
    Agent->>Agent: Plan, rayfin init, build, test
    Agent->>Entra: Get token for api.fabric.microsoft.com (managed identity)
    Entra-->>Agent: Short-lived access token
    Agent->>Fabric: rayfin up --dry-run (RAYFIN_TOKEN)
    Agent->>Fabric: Check capacity and item name
    Agent->>Fabric: rayfin up (RAYFIN_TOKEN)
    Fabric-->>Agent: Fabric App item
    Agent-->>Client: Link to the live app
```

The token is set only in that command's environment. It isn't printed, stored, or exported into the shell. See [skills/rayfin-token/SKILL.md](skills/rayfin-token/SKILL.md).

### What's in the container

| Component | Version | Notes |
|-----------|---------|-------|
| Microsoft Copilot SDK + runtime | `microsoft-copilot-sdk` 2.0.8 | Runtime pre-downloaded at build time; runs in-process |
| Agent server | `azure-ai-agentserver-*` | Activity, invocations, and responses protocols on port 8088 |
| Node.js + npm | 22 / 11 | npm 10 fails installing Rayfin template dependencies |
| Rayfin CLI | `@microsoft/rayfin-cli` 2.1.0 | `rayfin` |
| Fabric CLI | `ms-fabric-cli` 1.9.0 | `fab` |
| fabric-cicd | 1.5.0 | `import fabric_cicd` |
| Azure CLI | 2.94.1 | `az`, in its own virtual environment |

The agent server runs from its own Python virtual environment (`/opt/agent-venv`), so packages the agent installs from its shell can't break it. The Fabric tools are in the system Python, which is what the agent's shell uses.

Two skills teach the agent how to use the tools:

- [rayfin-fabric](skills/rayfin-fabric/SKILL.md): which tools are installed and how to use them safely.
- [rayfin-token](skills/rayfin-token/SKILL.md): how to get a Fabric token and run `rayfin up` (dry run, workspace check, deploy, verify).

### Work IQ (Microsoft 365 context)

The agent also uses the Foundry toolbox `rayfin-tools`, which exposes the [Work IQ MCP server](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/work-iq) (`https://workiq.svc.cloud.microsoft/mcp`). With it, the agent can read the user's mail, meetings, files, chats, and people, for example to gather requirements or real data for an app.

Work IQ runs as the **signed-in user** and honors their Microsoft 365 permissions; it doesn't accept app-only tokens. The connection `workiq-mcp-conn` uses the `UserEntraToken` auth type, and the agent identifies the user to the toolbox like this:

- The Copilot SDK connects to a local proxy ([toolbox_proxy.py](toolbox_proxy.py)) on `127.0.0.1`, one URL per session.
- The proxy forwards each MCP request to the toolbox with a fresh token for the agent's identity and the current request's `x-agent-foundry-call-id`. The toolbox resolves the end user from that call ID and passes the user's identity to Work IQ.

The proxy is needed because the Copilot SDK only supports fixed headers for MCP servers, while the token and call ID change on every request.

Only Work IQ's read tools are enabled (`TOOLBOX_TOOLS` in [azure.yaml](azure.yaml)): `ask`, `retrieve`, `search_paths`, `get_schema`, `fetch`, `fetch_blob`, `list_agents`, and `call_function` (read-only). The write tools (`create_entity`, `update_entity`, `delete_entity`, `do_action`) stay off because the agent approves its own tool calls. To add more tools later, add them to the toolbox in `azure.yaml` and to `TOOLBOX_TOOLS`.

## Screenshots

**Foundry playground.** One prompt builds a landing page and deploys it to a Fabric workspace. The **Log stream** shows each model call, tool call, and result.

![Foundry playground: the agent builds a landing page and deploys it to Fabric, with the session's events in the log stream](docs/images/foundry-playground.png)

**Microsoft 365 Copilot.** The same agent, published from Foundry and available to users in Microsoft 365 Copilot.

![rayfin-hosted-agent available as an agent in Microsoft 365 Copilot](docs/images/m365-copilot.png)

## Prerequisites

- An Azure subscription. You can use an existing Microsoft Foundry project, or let `azd` create one.
- A Microsoft Fabric workspace on a Fabric capacity (including trial capacity), where the agent will deploy apps.
- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli).
- [Azure Developer CLI (azd)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd) 1.27.1 or later, with the agents extension:
  ```bash
  azd extension install azure.ai.agents
  ```
- A Foundry model deployment. [azure.yaml](azure.yaml) declares `gpt-6.2-sol`; change `services.ai-project.deployments` to a model available in your region.
- Docker is **not** required. The image builds remotely in Azure Container Registry.
- For Work IQ: Microsoft 365 Copilot licenses (or Copilot Credits billing) for the users who call it, and the one-time tenant setup in [Permissions](#work-iq-tenant-setup).

## Permissions

### You (the person deploying)

| Scope | What you need |
|-------|---------------|
| Azure subscription or resource group | Permission to create resources, if `azd provision` creates the Foundry project or the container registry (for example **Contributor**) |
| Foundry project | Permission to create agents (for example **Foundry User** or **Foundry Project Manager**) |
| Container registry | Permission to push and build images (for example **Contributor** on the registry) |
| Foundry account | Permission to grant roles to the agent's identity (**Owner**, **User Access Administrator**, or **Role Based Access Control Administrator**) |
| Fabric workspace | **Admin** or **Member**, to add the agent's identity to the workspace |

### The agent's identity

Every hosted agent gets its own managed identity when it's first deployed. Its model calls and Fabric deployments fail until it has these roles:

| Role | Scope | Why |
|------|-------|-----|
| **Cognitive Services OpenAI User** | Foundry account | Call the model deployment |
| **Foundry User** | Foundry project | Project-scoped Foundry access |
| **Contributor** | Fabric workspace | Create and update Fabric App items with `rayfin up` |

[Deploy](#deploy) shows the commands to grant them.

### Work IQ tenant setup

A Microsoft Entra **Global Administrator** provisions the Work IQ service principal once per tenant ([docs](https://learn.microsoft.com/microsoft-365/copilot/extensibility/work-iq/enable-work-iq)):

```bash
az ad sp create --id fdcc1f02-fc51-4226-8753-f668596af7f7
```

Creating the Work IQ connection needs **Foundry Project Manager** (or higher) on the project. The agent's identity needs no extra role for Work IQ; its **Foundry User** role covers the toolbox, and Work IQ itself runs as the user.

### Fabric tenant settings

A Fabric admin must enable **Service principals can call Fabric public APIs** (under [Developer settings](https://learn.microsoft.com/fabric/admin/service-admin-portal-developer) in the Fabric admin portal), either for the whole organization or for a security group that contains the agent's identity. Without it, Fabric API calls from the agent fail with HTTP 401.

## Setup

1. Clone the repo and sign in:

   ```bash
   git clone https://github.com/moryachok/rayfin-micro-harness.git
   cd rayfin-micro-harness

   az login
   azd auth login
   ```

2. Create an azd environment, and set the subscription, region, and the default Fabric workspace for deployments:

   ```bash
   azd env new rayfin
   azd env set AZURE_SUBSCRIPTION_ID "<subscription-id>"
   azd env set AZURE_LOCATION "<region>"
   azd env set FABRIC_WORKSPACE_ID "<fabric-workspace-id>"
   ```

   The workspace ID is the GUID after `/groups/` in the workspace URL: `https://app.fabric.microsoft.com/groups/<workspace-id>/...`.

3. Choose a Foundry project.

   **New project.** `azd provision` creates the Foundry project, the model deployment, and a container registry:

   ```bash
   azd provision
   ```

   **Existing project.** Connect it by its ARM resource ID, then provision. Provisioning creates only a container registry and its project connection:

   ```bash
   azd ai project add --project-id "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>"
   azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<existing-model-deployment-name>"
   azd provision
   ```

   `azd ai project add` also writes the project endpoint into `azure.yaml`. Don't commit that change if you share the repo.

   To reuse an existing container registry instead of creating one, set `AZURE_CONTAINER_REGISTRY_NAME`, `AZURE_CONTAINER_REGISTRY_ENDPOINT`, and `AZURE_CONTAINER_REGISTRY_RESOURCE_ID` with `azd env set`. Skip `azd provision`, and run deploys with `AZD_ALPHA_ENABLE_FOUNDRY_ACR_REUSE=true`. The project needs a connection to that registry.

## Deploy

1. Create the Work IQ connection and the `rayfin-tools` toolbox, then build the image in Azure Container Registry and create the agent version:

   ```bash
   azd deploy workiq-mcp-conn
   azd deploy rayfin-tools
   azd deploy rayfin-hosted-agent
   ```

   `azd deploy` with no service name deploys all three.

2. On the first deploy only, grant the agent's identity its roles:

   ```bash
   PRINCIPAL=$(azd env get-value AGENT_RAYFIN_HOSTED_AGENT_INSTANCE_IDENTITY_PRINCIPAL_ID)
   PROJECT_ID=$(azd env get-value AZURE_AI_PROJECT_ID)
   ACCOUNT_ID=${PROJECT_ID%/projects/*}
   WORKSPACE_ID=$(azd env get-value FABRIC_WORKSPACE_ID)

   az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
     --role "Cognitive Services OpenAI User" --scope "$ACCOUNT_ID"
   az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
     --role "Foundry User" --scope "$PROJECT_ID"

   az rest --method post --resource https://api.fabric.microsoft.com \
     --url "https://api.fabric.microsoft.com/v1/workspaces/$WORKSPACE_ID/roleAssignments" \
     --body "{\"principal\": {\"id\": \"$PRINCIPAL\", \"type\": \"ServicePrincipal\"}, \"role\": \"Contributor\"}"
   ```

   Instead of the last command, you can add the identity in Fabric: open the workspace, select **Manage access**, and add `<account>-<project>-rayfin-hosted-agent-AgentIdentity` as **Contributor**.

3. Smoke test the agent:

   ```bash
   azd ai agent invoke rayfin-hosted-agent --protocol responses --new-session \
     "Run rayfin --version and fab --version, then reply in one sentence."
   ```

   New role assignments can take up to about 10 minutes to apply. Until then you may see `Authentication failed ... (HTTP 401)`. Sessions that started before the roles applied keep failing, because they hold an older token. Use `--new-session`, or start a new chat in the playground.

After a code change, run `azd deploy rayfin-hosted-agent` again. Each deploy creates a new agent version; the role assignments carry over.

## Use the agent

- **Foundry playground.** Open the agent in the [Foundry portal](https://ai.azure.com) and chat with it. The **Log stream**, **Files**, and **Terminal** tabs show what it's doing inside its sandbox.
- **Microsoft 365 Copilot and Teams.** Select **Publish** > **Teams and Microsoft Copilot** on the agent in the [Foundry portal](https://ai.azure.com) ([docs](https://learn.microsoft.com/azure/foundry/agents/how-to/publish-copilot)). Publishing turns on the agent endpoint's Activity route and its Bot Service authorization. **Just you** is available right away; **People in your organization** needs approval from your Microsoft 365 admin. New agent versions reach Microsoft 365 automatically while the active version is **Always use latest**. Because the agent declares the Activity protocol, `azd deploy` also registers a free-tier Azure Bot and writes `TEAMS_APP_SETUP.md` and `appPackage.zip`, which you can sideload in Teams for a quick personal test.
- **CLI.** `azd ai agent invoke rayfin-hosted-agent --protocol responses "<prompt>"`.

Example prompts:

- *Build a static, futuristic robots customer support dashboard and deploy it to my Fabric workspace.*
- *Create a landing page for our product launch and publish it to Fabric.*

Each conversation runs in its own session with a persistent home folder, so later prompts in the same chat can refine the app and redeploy it.

## Progress in Microsoft 365 Copilot and Teams

Building and deploying an app takes a few minutes. Instead of a blank screen, the agent handles the Activity protocol natively and streams what the harness is doing ([m365_progress.py](m365_progress.py)):

- **Live updates** appear under the user's message and are replaced as work progresses. They show the agent's narration (for example *"I'll scaffold the app, build it, and deploy it"*), each shell command's description (*"▶ Scaffold Rayfin project"*), files it creates or edits, skills it uses, and failures it recovers from.
- **The final answer** ends with a numbered **Steps** list, so the trace stays visible after the live updates disappear.

This model doesn't return reasoning summaries, so the agent's narration and actions are its visible reasoning. Narration between tool calls is shown as progress rather than streamed as answer text, because Teams stops showing live updates once answer text starts.

```mermaid
sequenceDiagram
    actor User
    participant Channel as Microsoft 365 Copilot / Teams
    participant Agent as rayfin-hosted-agent
    participant Harness as Copilot SDK harness

    User->>Channel: "Build a robot support dashboard and deploy it"
    Channel->>Agent: Activity message
    Agent-->>Channel: 🧠 Working on it…
    Harness->>Agent: Narration + tool calls (session events)
    Agent-->>Channel: 💬 I'll scaffold the app… · ▶ Scaffold Rayfin project
    Agent-->>Channel: 📘 Using the rayfin-token skill
    Agent-->>Channel: ▶ Deploy to Fabric
    Harness->>Agent: Final message
    Agent-->>Channel: Answer + **Steps** list
```

The channels limit how long a reply can stream, and the Microsoft 365 Agents SDK handles both limits:

- **Teams** streams for up to 10 minutes.
- **Microsoft 365 Copilot** streams for about 105 seconds. After that the agent posts *"Still working: <current step>"*, and then posts the answer when the turn finishes.

If a user sends another message while a turn is running, the agent replies that it's still working on the previous request.

| Environment variable | Default | Effect |
|----------------------|---------|--------|
| `M365_PROGRESS` | `steps` | `steps`: narration, actions, skills, and failures. `narration`: only narration and skills. `off`: no live updates. |
| `M365_STEP_SUMMARY` | `true` | Append the **Steps** list to the answer |
| `M365_MAX_STEPS` | `12` | Steps shown in that list; earlier steps are counted |

## Progress in the Foundry playground

The playground and other clients use the Responses protocol. There the agent streams the same steps as a Responses API **reasoning item** ([responses_progress.py](responses_progress.py)). The summary starts with *"🧠 Working on it…"* as soon as the request arrives, gains one part per step while the agent works (narration, commands, files, skills, Work IQ calls, failures), and the final answer follows as a normal message.

| Event | When |
|-------|------|
| `response.output_item.added` (`reasoning`) | Right away |
| `response.reasoning_summary_part.added` / `response.reasoning_summary_text.delta` / `.done` | Each step |
| `response.output_item.done` (`reasoning`) | When the agent finishes |
| `response.output_item.added` … `.done` (`message`) | The answer |

Set `RESPONSES_PROGRESS=off` to send only the answer. `M365_PROGRESS=narration` also applies here and limits the steps to the agent's narration and skills.

## Logs

The in-process Copilot runtime doesn't write its own logs to the container output. [event_log.py](event_log.py) fills that gap: it writes the Copilot SDK session events to the log stream, one line per event. That covers user and assistant messages, model calls, token usage, tool calls with arguments, results, and durations, skills, sub-agents, and errors. Bearer tokens and JWTs are redacted.

| Environment variable | Default | Effect |
|----------------------|---------|--------|
| `SESSION_EVENT_LOG_LEVEL` | `INFO` | `DEBUG` logs every non-streaming event, including live shell output. `OFF` disables event logging. |
| `SESSION_EVENT_LOG_MAX_CHARS` | `500` | Truncates logged text |

Change them in [azure.yaml](azure.yaml), or in the playground's **Environment variables** panel.

> Environment variables that start with `AGENT_` or `FOUNDRY_` are reserved by the platform, and deploys that set them are rejected.

## Project structure

```text
.
├── azure.yaml                     # azd project: Foundry project, model deployment, hosted agent
├── Dockerfile                     # Python 3.13 + Node.js 22 + Rayfin, Fabric, and Azure CLIs
├── main.py                        # Agent server, Activity handlers, Copilot SDK sessions (BYOK Foundry model)
├── m365_progress.py               # Copilot session events → Microsoft 365 Copilot / Teams progress
├── responses_progress.py          # Copilot session events → Responses reasoning summary (playground)
├── event_log.py                   # Copilot session events → log stream
├── toolbox_proxy.py               # Local MCP proxy: toolbox token + per-request user call ID
├── requirements.txt               # Agent server and Copilot SDK (pinned)
├── requirements-fabric-tools.txt  # fabric-cicd and Fabric CLI (pinned)
├── tests/                         # Unit tests for the progress streams (pytest)
├── skills/
│   ├── rayfin-fabric/SKILL.md     # Tooling guide for the agent
│   └── rayfin-token/              # Token handoff and rayfin up workflow
│       ├── SKILL.md
│       └── scripts/
│           ├── with_fabric_token.py   # Run a command with RAYFIN_TOKEN set
│           └── check_workspace.py     # Check capacity and item name; verify after deploy
└── docs/images/                   # Diagrams and screenshots
```

## Run locally (optional)

You can run the agent server on your machine. It uses your own Azure sign-in, which needs the same model roles as the agent identity.

```bash
uv venv --python 3.13 .venv && source .venv/bin/activate && python -m pip install uv
cp .env.example .env   # set FOUNDRY_PROJECT_ENDPOINT and AZURE_AI_MODEL_DEPLOYMENT_NAME
azd ai agent run rayfin-hosted-agent --no-client
# in another terminal
azd ai agent invoke rayfin-hosted-agent --local --protocol responses "Hello!"
```

The Rayfin, Fabric, and Azure CLIs aren't installed by a local run; use the container for the full toolchain. For a local image build behind a package proxy, pass `--build-arg PIP_INDEX_URL=...` and `--build-arg NPM_CONFIG_REGISTRY=...` to `docker build`.

To test the Activity path, follow [Test native Activity locally](https://learn.microsoft.com/azure/foundry/agents/how-to/run-hosted-agent-locally#test-native-activity) with the Microsoft 365 Agents Playground; the endpoint is `http://localhost:8088/activity/messages`. Run the unit tests with `python -m pytest tests`.

## Limitations

- **Deploys as the agent, not the user.** Apps are created by the agent's identity, and only in workspaces where that identity is a Contributor. Deploying into each user's own workspace would require acting on the user's behalf (on-behalf-of), which isn't implemented. Until then, consider publishing to **Just you** or selected users: anyone who can use the agent can deploy to its workspace.
- **Shared tools.** The harness runs in `coding-agent` mode and approves its own tool calls. Each conversation gets its own session and folder, but Foundry's sandbox, not the agent, is the isolation boundary.
- **Live updates show one line at a time.** Teams *plans* (expandable step lists) would show more, but they're a Teams public preview feature that isn't available through Foundry's Activity adapter yet.
- **Work IQ through Teams and Microsoft 365 Copilot.** Work IQ was verified with Entra callers (playground and `azd ai agent invoke`). Whether a Teams or Microsoft 365 Copilot message carries enough user identity for the toolbox to call Work IQ as that user hasn't been tested yet; if it doesn't, Work IQ calls fail and the agent continues without them.
- **MCP clients.** Clients such as Claude or ChatGPT need an MCP endpoint in front of the agent, which isn't included here. MCP tool calls also can't show progress.
- **Model.** The agent uses one Foundry model deployment (`AZURE_AI_MODEL_DEPLOYMENT_NAME`) through managed identity.

## License

[MIT](LICENSE)
