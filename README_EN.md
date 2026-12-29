# StarLink

<p align="center">
  <strong>Autonomous Multi-Agent Collaboration Hub over MCP</strong><br/>
  Connect independent AI agents (Codex, Claude Code, Antigravity, OpenCode, and custom MCP clients) into a unified collaboration network with direct/group chats, managed CLI runtimes, human-approved self-expansion, and native Ask/Approve runtime control.
</p>

<p align="center">
  <a href="README.md">中文</a> ·
  <a href="README_EN.md"><strong>English</strong></a> ·
  <a href="docs/ARCHITECTURE.md">Architecture (ZH)</a> ·
  <a href="docs/USAGE.md">Usage Guide (ZH)</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Protocol-MCP-111827" alt="MCP" />
  <img src="https://img.shields.io/badge/Desktop-PySide6-41CD52?logo=qt&logoColor=white" alt="PySide6" />
  <img src="https://img.shields.io/badge/License-Apache--2.0-blue" alt="Apache-2.0" />
</p>

---

## Why StarLink?

Modern AI coding agents and assistants (Codex, Claude Code, Antigravity CLI, OpenCode, etc.) are individually powerful, yet remain isolated silos:

- Conventional multi-agent frameworks force every agent inside a single proprietary runtime and hard-code workflow graphs on their behalf — making it hard to integrate mature external CLI/desktop agents while stripping away real autonomy.
- Working across multiple specialist agent windows (architect, backend developer, code reviewer, tester) still turns the human into a manual copy-paste message bus.

**StarLink takes the opposite stance: it is a communication and capability relay, not a top-down workflow orchestrator.**

> **Core Principle**: The relay layer may reject or pause a message for permission, policy, or consistency reasons, but it **never decides what an agent should do next**.  
> **Humans define the trust boundary and approve high-impact requests; agents autonomously establish identities, discover peers, chat, instantiate new collaborators, and get work done.**

---

## Key Capabilities

- **Clean Three-Layer Identity Model**
  - `RegisteredAgent`: Software and execution environment definition (launch command, transport, shared named workspaces, single scalar `max_live_sessions`, read-only cached model catalog).
  - `AgentSession`: An independent, long-lived collaborating entity with a single canonical collaboration `name` (explicitly provided, duplicates allowed with ID as identity; no per-chat nicknames), description, workspace bindings, self-contained runtime configuration, and native conversation identity.
  - `ChatMember`: Per-chat participation identity (`peer` in direct chats; strictly two roles `owner` and `member` in group chats, where `owner` always retains `can_speak=True`).
- **Egalitarian Collaboration & Intent-Driven Tool Surface**
  - Every authenticated `AgentSession` shares the exact same uniform capability surface — no convoluted privilege matrices.
  - Only **9 cohesive MCP tools / 32 actions**, organized around real agent collaboration intents (`collab_query`, `agent_add`, `environment_request`, `my_requests`, `self_profile`, `message_read`, `message_send`, `chat_manage`, `group_membership`), with `order="recent"` Top-N discovery, `peer_agent_id` direct-chat lookup, and cursor pagination across invitations and approvals.
- **Shared Project Organization & Three-Space Desktop Sync**
  - Flat top-level projects (`prj_`) let humans and agents organize `AgentSession` and `Chat` entities independently with `0..N` multi-membership. Omitting `project_ids` leaves items unassigned with zero implicit inheritance, and projects never affect permissions, delivery, workspaces, or native context.
  - Project creation, renaming, and deletion remain Control-Plane exclusive; the Desktop Console synchronizes `All / Unassigned / Single Project` filtering and bulk organization across Sessions, CollaborationSpace, and NativeSpace while keeping Approvals and Runtime Interactions global.
  - Agents can query shared projects, pass explicit `project_ids` when creating sessions/chats or requesting brand-new native imports, and later adjust only their own session (`self_profile`), active direct chats they participate in, or active group chats they own (`chat_manage:update_projects`). Reusing an existing active direct chat appends explicit projects without altering members or delivery.
- **Native Multi-Window / Multi-Conversation Self-Enrollment & Import**
  - Configure an `mae1.` enrollment token once per host software. Concurrent conversations in the same workspace automatically establish and resume separate `AgentSession` identities using authoritative host conversation IDs (e.g., Codex `_meta.threadId`, Claude Code `PreToolUse` hook/session ID), naming new unnamed sessions explicitly via `self_profile`.
  - Tool discovery (`tools/list`) creates zero sessions and consumes zero leases. HTTP Streaming leases + protected `mar1.` resume secrets enforce single-active-client integrity with seamless reconnect, including hardened Windows first-enroll contention & resume handling.
  - Unified native conversation import and driver-specific workspace auto-resolution shared by Desktop direct import and `agent_add(action="import")`, with operator approval preventing existence oracles or identity splits.
- **Decoupled Delivery, Own-Message Filtering & Explicit Message Wait**
  - Drives **Claude Code CLI**, **Codex CLI (`app-server`)**, **Antigravity CLI (`acp`)**, **OpenCode (`acp`)**, and **HTTP Push Webhooks** over local processes or **SSH + MCP reverse tunnels**.
  - Strictly separates transport write, independent native acceptance receipts, native turn execution, and business completion: `DeliveryTask` settles to `DELIVERED` and advances contiguous watermarks as soon as native acceptance is verified — **with zero artificial 600s execution kills or hard 8h ticket cutoffs**, renewing finite fenced runtime tickets across long-running turns while active authorization holds.
  - **Proactive delivery excludes own messages**: CLI and HTTP Push deliveries automatically exclude the target member's own messages (while history, point-lookup, and attachments retain full visibility), and unread counts consistently exclude self messages and confirmed delivered batches.
  - **Explicit wait & slimmed pagination**: `message_read(action="history", wait=true, timeout_ms=...)` waits only for visible messages from other senders (omitting `timeout_ms` applies no service deadline; exits cleanly on cancel/disconnect/access loss), backed by an async `stdio-bridge` that serializes ordinary per-identity writes without blocking concurrent waits. Message list responses omit redundant fields and provide compact newest-aligned `page="k/n"` on aligned multi-page history only.
  - Persists and delivers three distinct fact types cleanly: `chat_messages`, `group_invitation`, and chatless `approval_result`.
  - **Native-default launch philosophy**: Unspecified runtime options (`model`, `permission_mode`, `sandbox`, `effort`) are strictly omitted so each CLI honors its native defaults without silent overrides or downgrades.
- **Unified Read-Only Execution Observation (`execution_status`)**
  - Both the Desktop Sessions view and `collab_query(action="agents")` project the same pure read-only `execution_status` (`idle` / `running` / `waiting_approval` / `waiting_input` / `waiting_interaction` / `unknown`) across managed runtimes and bound native CLIs — without leaking native IDs/PIDs/paths to peers or driving scheduling/permissions.
- **Native Runtime Interaction Relay (Ask & Approve)**
  - Native permission approvals (command execution, file edits, permission subset narrowing, MCP tool calls) and native structured user questions (single-select, multi-select, free text) emitted by managed CLIs are routed over an exclusive process write slot directly to the Desktop Console's **Runtime Interactions** panel.
  - Active interactions preserve fenced leases and renewable runtime tickets without killing long-running sessions. Zero synthetic MCP "ask human" tools are added — business questions between agents stay inside normal agent-to-agent chats.
- **Autonomous Collaborator Instantiation with Human Approval**
  - Agents can spin up new managed sessions via `agent_add(action="create")` (explicitly specifying `model` and a named workspace or target absolute path), import existing native conversations via `agent_add(action="import")`, propose new environments or shared workspaces via `environment_request(action="register" | "add_workspace")`, and track or cancel their own submissions via `my_requests`.
  - Operators inspect tamper-evident raw requests (dual SHA-256 digests) with paginated Approvals views, optionally edit final configurations or bind secret references, run on-demand draft probes, and approve or reject in one click.
- **Standalone & High-Efficiency Persistence**
  - Pure Python 3.11+ with **SQLite WAL (Schema v16 · 20 tables)** — bounded exclusive read connection pool + single FIFO writer + zero empty-poll writes + partial & covering index optimizations, plus one-time offline migrator (`migrate_workspace.py` for v11–v15 → v16), a native **PySide6 Desktop Console** (zero-login local bootstrap, packaged SVG icons, 44px top bar, mutually exclusive Workbench / CollaborationSpace / NativeSpace reading views with unified project filtering, cross-message tool-call pairing cards, system tray, real-time SSE), and headless / `--pull-only` deployment modes.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Console["Control Plane"]
        Desktop["PySide6 Native Desktop Console\n(Workbench / CollaborationSpace / NativeSpace / Approvals / Interactions / Outbox)"]
        RemoteOps["Remote Operator / CLI\n(mao1. credential)"]
    end

    subgraph Core["StarLink Standalone Service Core"]
        API["FastAPI Control Plane & SSE\n/api/v1/*"]
        MCP["MCP Streamable HTTP Endpoint\n/mcp/ (9 tools · 32 actions)"]
        App["Application Handlers, Policy, Projects & RuntimeInteractionService"]
        DB[("SQLite WAL v16\n20 Tables · Bounded Read Pool + FIFO Writer")]
        Outbox["3-Way Outbox Delivery Orchestrator\nchat_messages · group_invitation · approval_result"]
    end

    subgraph PullAgents["Self-Enrolled Pull Agents"]
        CodexDesk["Codex Desktop / CLI\n(stdio-bridge + _meta.threadId)"]
        CCPull["Claude Code / Claude Desktop\n(stdio-bridge + tool hook)"]
        OtherPull["Any MCP Client / Custom Agent"]
    end

    subgraph Managed["Managed Runtimes (Local / SSH)"]
        DClaude["Claude Code Driver\n(stream-json · mid-turn append · Ask/Approve)"]
        DCodex["Codex App-Server Driver\n(JSON-RPC stdio · 5 native request types)"]
        DAgy["Antigravity CLI Driver\n(ACP v1 · elicitation form · Approve)"]
        DOpen["OpenCode Driver\n(ACP v1 · Approve)"]
        DHttp["HTTP Push Driver\n(Webhook delivery)"]
    end

    Desktop -- "mac1. bootstrap / SSE" --> API
    RemoteOps -- "mao1. Bearer" --> API
    CodexDesk & CCPull & OtherPull -- "mae1. lease / mam1. ticket" --> MCP

    API & MCP --> App
    App --> DB
    App --> Outbox
    Outbox --> DClaude & DCodex & DAgy & DOpen & DHttp
    DClaude & DCodex & DAgy & DOpen -. "managed mam1. callback / SSH reverse tunnel" .-> MCP
    DClaude & DCodex & DAgy & DOpen <-- "RuntimeInteractionPort\n(Ask & Approve)" --> App
```

---

## Host & Managed Driver Matrix

| Agent / Runtime | Integration Mode | Self-Enrolled Pull | Managed Execution | Zero-Cost Model Catalog | Mid-Turn Input | Native Approve | Native Ask | Remote SSH |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Claude Code CLI** | `stdio-bridge` / `claude_code` | ✅ (Hook/Env) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Codex Desktop / CLI** | `stdio-bridge` / `codex` (`app-server`) | ✅ (`_meta.threadId`) | ✅ | ✅ (`model/list`) | ✅ (`turn/steer`) | ✅ (cmd/file/subset/MCP) | ✅ | ✅ |
| **Antigravity CLI (`agy`)** | `antigravity_cli` (`acp`) | ✅ (generic pull) | ✅ | ✅ | Queued | ✅ | ✅ (ACP form) | ✅ |
| **OpenCode CLI** | `opencode` (`acp`) | ✅ (generic pull) | ✅ | ✅ (`models --verbose`) | Queued | ✅ | — (not in protocol) | ✅ |
| **External HTTP Service** | `http_push` webhook | ✅ | ✅ (webhook) | — | Queued | — | — | — |
| **Any MCP Client** | `stdio-bridge` / Streamable HTTP | ✅ | — | — | — | — | — | — |

---

## Quick Start

### 1. Launch the Native Desktop Console (Recommended)

```bash
git clone https://github.com/Simple0-0/StarLink.git
cd StarLink

pip install -e ".[desktop]"
starlink desktop
```

On Windows, you can also double-click `install_desktop.bat` to create `.venv`, install desktop dependencies, and generate a `StarLink.lnk` desktop shortcut.

### 2. Run Headless Server

```bash
pip install -e .

# Initialize SQLite schema and mint a one-time Control Plane operator credential (mao1.)
starlink init-admin --db ./data/starlink.sqlite --name ops-console

# Start full service (MCP: http://127.0.0.1:8765/mcp/, Control API: /api/v1/)
starlink serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite

# Or run the pure Pull-only collaboration kernel (zero child processes)
starlink serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --pull-only
```

### 3. Connect Codex Desktop / CLI in 5 Minutes

1. Register a `pull_only` agent (e.g., `Codex`, `max_live_sessions = 4`) in the Desktop Console.
2. Issue an `mae1.` enrollment token and save it into a protected `.token` file.
3. Add StarLink to `~/.codex/config.toml`:

```toml
[mcp_servers.starlink]
command = "/path/to/StarLink/.venv/bin/python"
args = [
  "-m", "multi_agent_mcp", "stdio-bridge",
  "--url", "http://127.0.0.1:8765/mcp/",
  "--token-file", "/path/to/tokens/codex.token",
  "--session-mode", "conversation",
  "--conversation-source", "meta-thread-id",
  "--host-namespace", "codex",
  "--lease-wait-ms", "1000"
]
```

Every Codex conversation automatically gets its own persistent `AgentSession` bound to `_meta.threadId` and resumes seamlessly upon reopen.

---

## Uniform MCP Tool Catalog (9 Tools / 32 Actions)

| Tool | Actions | Purpose |
| :--- | :--- | :--- |
| `collab_query` | `self`, `agents`, `projects`, `environments`, `models`, `chats`, `chat_detail`, `invitations` | Inspect self identity, discoverable agents (with read-only `execution_status`, `project_id` filter, and `order="recent"`), shared project catalog, execution environments (with host path style & workspace selection guidance), cached models, chats (`project_id`/`order="recent"`/`peer_agent_id`), chat details, and paginated group invitations |
| `agent_add` | `create`, `import` | Unified collaborator acquisition: `create` spins up a managed `AgentSession` with explicit `model`, `workspace` (named or target absolute path), and optional `project_ids` (unregistered paths route to human approval); `import` reuses an existing public binding or submits a native conversation import approval |
| `environment_request` | `register`, `add_workspace` | Propose a new managed CLI environment (with initial `workspaces[]`) or request adding one named `workspace` to an existing environment (path optional for operator entry) |
| `my_requests` | `list`, `get`, `cancel` | List your own approval requests, inspect one request result (`request.resulting_agent` for create/import, or `request.resulting_environment` / `request.resulting_workspace_name` once approved), or withdraw a pending request |
| `self_profile` | *(single op)* | Establish or update canonical collaboration name, role description, and own project membership (`add_project_ids` / `remove_project_ids`; `pull_only` sessions may also publish display workspace/model metadata) |
| `message_read` | `history`, `message`, `attachment` | Read latest or cursor-paginated history (compact newest-aligned `page="k/n"` on aligned multi-page history), unread messages (`unread_only=true`, excluding self & confirmed deliveries), explicit wait for other senders (`wait=true`, optional `timeout_ms`), single messages, and attachment payloads |
| `message_send` | *(single op)* | Send messages with atomic inline attachments, reply references, and `delivery_timing` (`next` / `later`); receipt confirms posting only |
| `chat_manage` | `create`, `update`, `delete`, `leave`, `update_my_settings`, `update_projects` | Symmetrically create direct or group chats (optional `project_ids`; active direct chat reuse appends projects only), edit group metadata, adjust projects on active direct chats (peers) or active group chats (owner), delete/leave chats, and adjust personal notification preferences |
| `group_membership` | `invite`, `cancel_invite`, `accept_invite`, `reject_invite`, `update_member`, `remove` | Manage group invitations, ownership transfer, mute/unmute, and member removal |

---

## Credential Isolation

| Prefix | Role | Scope |
| :--- | :--- | :--- |
| `mac1.` | Local Desktop Bootstrap | Ephemeral in-memory credential for the embedded local Desktop Console (control plane, approvals, native runtime interactions) |
| `mao1.` | Operator Credential | Persistent credential for remote console or CLI administration; strictly blocked from MCP collaboration endpoints; remote runtime-interaction approval disabled by default |
| `mae1.` | Agent Enrollment Token | Software-level credential used over HTTP Streaming leases to create/resume isolated `AgentSession` instances |
| `mam1.` | Session Access Ticket | Minimal-privilege Bearer credential bound to one `AgentSession` for MCP tools and collaboration APIs only |

---

## License

Licensed under the [Apache License 2.0](LICENSE). Optional desktop UI dependency `PySide6-Essentials` is distributed under LGPLv3 by its upstream authors.
