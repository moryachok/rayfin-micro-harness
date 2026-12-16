FROM node:22-bookworm-slim AS node

FROM python:3.13-slim

# Package indexes default to the public registries (used by the remote ACR build).
# Override them for local builds behind a proxy, e.g.
#   docker build --build-arg PIP_INDEX_URL=... --build-arg NPM_CONFIG_REGISTRY=... .
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG NPM_CONFIG_REGISTRY=https://registry.npmjs.org/
ARG RAYFIN_CLI_VERSION=2.1.0
ARG AZURE_CLI_VERSION=2.94.1
# npm 10 fails installing Rayfin template dependencies ("reading 'edgesOut'"); npm 11 works.
ARG NPM_VERSION=11.21.3

ENV PYTHONNOUSERSITE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore

# git lets the agent clone and work with repositories in the session workspace ($HOME).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 + npm for the Rayfin CLI.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install -g "npm@${NPM_VERSION}" \
    && node --version && npm --version

# Rayfin CLI (`rayfin`).
RUN npm install -g "@microsoft/rayfin-cli@${RAYFIN_CLI_VERSION}" \
    && npm cache clean --force \
    && rayfin --version

# Fabric tooling in the system Python, which is what the agent's shell resolves
# `python`, `pip`, and `fab` to: Fabric CLI (`fab`) and fabric-cicd (`import fabric_cicd`).
COPY requirements-fabric-tools.txt /tmp/
RUN pip install -r /tmp/requirements-fabric-tools.txt \
    && rm /tmp/requirements-fabric-tools.txt \
    && fab --version \
    && python -c "import fabric_cicd"

# Azure CLI (`az`) in its own venv: it pins many azure-* packages that would
# otherwise clash with fabric-cicd in the system Python.
RUN python -m venv /opt/azure-cli \
    && /opt/azure-cli/bin/pip install "azure-cli==${AZURE_CLI_VERSION}" \
    && ln -s /opt/azure-cli/bin/az /usr/local/bin/az \
    && az version --output none

# The agent server and Copilot SDK live in their own venv, so packages the agent
# installs from its shell can't break the server.
ENV AGENT_VENV=/opt/agent-venv
WORKDIR /app
COPY requirements.txt ./
RUN python -m venv "$AGENT_VENV" \
    && "$AGENT_VENV/bin/pip" install -r requirements.txt

# Pre-stage the Copilot runtime in a fixed location shared by build and runtime,
# so the first request doesn't download it (the runtime $HOME is the session disk).
ENV COPILOT_CLI_EXTRACT_DIR=/opt/copilot-runtime
RUN "$AGENT_VENV/bin/python" -m copilot download-runtime --in-process \
    && chmod -R a+rX /opt/copilot-runtime

COPY . .
RUN "$AGENT_VENV/bin/python" -m compileall -q .

EXPOSE 8088

CMD ["/opt/agent-venv/bin/python", "main.py"]
