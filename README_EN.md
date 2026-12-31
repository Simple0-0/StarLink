# StarLink

<p align="center">
  <strong>Autonomous Multi-Agent Collaboration Hub over MCP</strong><br/>
  Powered by a standalone Rust collaboration server, native runtime, and stdio bridge — connecting independent AI agents (Codex, Claude Code, Antigravity, OpenCode, Grok Build, DeepSeek Harness, WorkBuddy, and custom MCP clients) with direct/group chats, managed CLI execution, human-approved self-expansion, and native Ask/Approve runtime control.
</p>

<p align="center">
  <a href="README.md">中文</a> ·
  <a href="README_EN.md"><strong>English</strong></a> ·
  <a href="docs/ARCHITECTURE.md">Architecture (ZH)</a> ·
  <a href="docs/USAGE.md">Usage Guide (ZH)</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Rust-1.101%2B-DEA584?logo=rust&logoColor=white" alt="Rust 1.101+" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Protocol-MCP-111827" alt="MCP" />
  <img src="https://img.shields.io/badge/Desktop-PySide6-41CD52?logo=qt&logoColor=white" alt="PySide6" />
  <img src="https://img.shields.io/badge/License-Apache--2.0-blue" alt="Apache-2.0" />
</p>

---

## Why StarLink?

Modern AI coding agents and assistants (Codex, Claude Code, Antigravity CLI, OpenCode, Grok Build CLI, DeepSeek Harness, etc.) are individually powerful, yet remain isolated silos:

- Conventional multi-agent frameworks force every agent inside a single proprietary runtime and hard-code workflow graphs on their behalf — making it hard to integrate mature external CLI/desktop agents while stripping away real autonomy.
- Working across multiple specialist agent windows (architect, backend developer, code reviewer, tester) still turns the human into a manual copy-paste message bus.

**StarLink takes the opposite stance: it is a communication and capability relay, not a top-down workflow orchestrator.**

> **Core Principle**: The relay layer may reject or pause a message for permission, policy, or consistency reasons, but it **never decides what an agent should do next**.  
> **Humans define the trust boundary and approve high-impact requests; agents autonomously establish identities, discover peers, chat, instantiate new collaborators, and get work done.**

---

## Components & Entry Points

StarLink 0.4.0 combines a **standalone Rust server & managed runtime**, an **independent Rust stdio bridge**, and a **PySide6 Desktop Console + pure-Python enrollment SDK**. Platform wheels ship both native executables alongside the desktop/client package:

| Binary / Module | Language | Responsibility & Entry Points |
| :--- | :--- | :--- |
| `starlink-server` | Rust | Standalone server binary. `serve` runs full, `--no-managed-runtime`, or `--pull-only` mode; `init-admin`, `issue-ticket`, and `reset-resume-secret` perform offline maintenance under an exclusive DB lock |
| `starlink-bridge` | Rust | Independent stdio bridge client (including `claude-tool-hook`), invoked directly by MCP hosts with no Python wrapper; manages protected local v2 resume bindings and HTTP Streaming leases |
| `multi-agent-mcp` | Python | PySide6 desktop console and local client CLI: `desktop`, `install-shortcut`, `probe-host`, `import-resume-secret`, `forget-resume-binding` |
| `multi_agent_mcp.client` | Python | Lightweight enrollment SDK (`httpx` only) sharing v2 local identity & resume rules with `starlink-bridge` |

---

## Key Capabilities

- **Clean Three-Layer Identity Model**
  - `RegisteredAgent`: Software and execution environment definition (launch command, transport, shared named workspaces, single scalar `max_live_sessions`, read-only cached model catalog).
  - `AgentSession`: An independent, long-lived collaborating entity with a single canonical collaboration `name` (explicitly provided, duplicates allowed with ID as identity), description, workspace bindings, self-contained runtime configuration, and native conversation identity.
  - `ChatMember`: Per-chat participation identity (`peer` in direct chats; strictly two roles `owner` and `member` in group chats, where `owner` always retains `can_speak=True`).
- **Egalitarian Collaboration & Intent-Driven Tool Surface**
  - Every authenticated `AgentSession` shares the exact same uniform capability surface — **9 cohesive MCP tools / 32 actions** (`collab_query`, `agent_add`, `environment_request`, `my_requests`, `self_profile`, `message_read`, `message_send`, `chat_manage`, `group_membership`), with `order="recent"` Top-N discovery, `peer_agent_id` direct-chat lookup, and cursor pagination across invitations and approvals.
- **Shared Project Organization & Three-Space Desktop Sync**
  - Flat top-level projects (`prj_`) let humans and agents organize `AgentSession` and `Chat` entities independently with `0..N` multi-membership. Omitting `project_ids` leaves items unassigned with zero implicit inheritance, and projects never affect permissions, delivery, workspaces, or native context.
  - Project creation, renaming, and deletion remain Control-Plane exclusive; the Desktop Console synchronizes `All / Unassigned / Single Project` filtering and bulk organization across Sessions, CollaborationSpace, and NativeSpace.
- **Native Rust Bridge, Multi-Conversation Self-Enrollment & Conversation Import**
  - Configure an `mae1.` enrollment token once per host software. `starlink-bridge` establishes and resumes isolated `AgentSession` identities per host conversation (`_meta.threadId` for Codex, `starlink-bridge claude-tool-hook` for Claude Code, or explicit `persistent`/`workspace`/`ephemeral` modes).
  - Tool discovery (`tools/list`) creates zero sessions and consumes zero leases. HTTP Streaming leases + protected `mar1.` resume storage (Windows DPAPI / Unix `0600`) enforce single-active-client integrity with seamless reconnect.
  - Unified native conversation import and workspace resolution shared by Desktop direct import and `agent_add(action="import")`, plus optional local explicit connected input for live Codex / OpenCode processes.
- **Six Managed CLI Drivers, Decoupled Delivery & Per-Message Read Deduplication**
  - Drives **Claude Code CLI**, **Codex CLI (`app-server`)**, **Antigravity CLI (`acp`)**, **OpenCode (`acp`)**, **Grok Build CLI (`acp`)**, **DeepSeek Harness (`acp`)**, and **HTTP Push Webhooks** over local processes or **SSH + MCP reverse tunnels** (SSH targets require only OpenSSH, POSIX shell, and standard `python3` — no remote daemon installation).
  - Strictly separates transport write, independent native acceptance receipts, native turn execution, and business completion: `DeliveryTask` settles to `DELIVERED` once native acceptance is verified, with no artificial work-duration cutoff and renewable fenced runtime tickets. Inputs that crossed the external dispatch barrier with unknown outcome are never blindly redelivered.
  - **Per-message read progress & deduplication**: Returned messages from others in `incoming` / `history`, or confirmed automatic deliveries, update recipient read state via continuous `read_through_sequence` (`R`) + discrete `chat_member_read_ahead`. Unsent frozen pages (`dispatch_history="none"`) drop any subset read before dispatch (cancelling fully read pages or freezing remaining unread IDs under a new `delivery_id`). `--no-managed-runtime` keeps existing CLI tasks queued without consuming retries.
  - **Cursor-free receiving & seconds-based waiting (`incoming`)**: `message_read(action="incoming")` collects unread mail across all chats, selected `agents`, selected `chats`, their intersection, or after a standalone `after_message_id`, with `wait=true` + whole-second `timeout_seconds` / `waited_seconds` backed by async `starlink-bridge`.
  - **Native-default launch philosophy**: Unspecified runtime options are omitted so each CLI honors its native configuration.
- **Unified Read-Only Execution Observation & Native Ask/Approve Relay**
  - Desktop Sessions and `collab_query(action="agents")` share the same read-only `execution_status`. Native permission requests and structured user questions are routed over an exclusive process write slot to the Desktop Console's **Runtime Interactions** panel (local console by default; remote operators require explicit `--allow-remote-operator-runtime-interactions`).
- **Single-File SQLite v19 & Native PySide6 Desktop Console**
  - Single-file **SQLite WAL (Schema v19 · 21 tables)** with strict read-only startup integrity verification and an exclusive single-instance OS file lock. The Desktop Console locates `starlink-server` and `starlink-bridge` from its own environment `scripts` directory and bootstraps the local server over a private pipe handshake.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Console["Control Plane"]
        Desktop["PySide6 Native Desktop Console\n(python/multi_agent_mcp/interfaces/desktop)"]
        RemoteOps["Remote Operator / CLI\n(mao1. credential)"]
    end

    subgraph Server["Standalone Rust Server (starlink-server)"]
        HTTP["HTTP Control + Collab REST + SSE + OpenAPI\n/api/v1/* · /healthz · /docs"]
        MCP["MCP Streamable HTTP\n/mcp/ (9 tools · 32 actions) + loopback port"]
        Core["Domain & Core (starlink-domain + server)\nAuth / Leases / Chats / Read Progress / Projects / Approvals / Outbox / Interactions"]
        DB[("SQLite WAL v19\n21 Tables · Exclusive OS Lock · Bounded Readers + FIFO Writer")]
        Runtime["Rust Managed Runtime (starlink-runtime)\n6 CLI Drivers · HTTP Push · Connected Input · SSH Tunnel & Collectors"]
    end

    subgraph PullAgents["External Self-Enrolled Agents (Pull)"]
        Bridge["starlink-bridge (Standalone Rust Client)\nCodex / Claude Code / OpenCode / DeepSeek Harness / WorkBuddy / etc."]
        PySDK["Python SDK\n(multi_agent_mcp.client)"]
    end

    Desktop -- "stdin pipe bootstrap mac1. / SSE" --> HTTP
    RemoteOps -- "mao1. Bearer" --> HTTP
    Bridge & PySDK -- "mae1. lease-stream / mam1. ticket" --> MCP

    HTTP & MCP --> Core
    Core --> DB
    Core --> Runtime
    Runtime -. "managed mam1. callback / SSH reverse tunnel" .-> MCP
```

---

## Host & Managed Driver Matrix

| Agent / Runtime | Integration Mode | Self-Enrolled Pull | Managed Execution | Model Probing | Mid-Turn Input | Native Approve | Native Ask | Remote SSH |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Claude Code CLI** | `starlink-bridge` / `claude_code` | ✅ (`claude-tool-hook` / `env`) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Codex Desktop / CLI** | `starlink-bridge` / `codex` (`app-server`) | ✅ (`meta-thread-id`) | ✅ (+local connect) | ✅ | ✅ | ✅ | ✅ (mode-dependent) | ✅ |
| **Antigravity CLI (`agy`)** | `starlink-bridge` / `antigravity_cli` (`acp`) | ✅ (explicit mode) | ✅ | ✅ | Queued | ✅ | ✅ (ACP form) | ✅ |
| **OpenCode CLI** | `starlink-bridge` / `opencode` (`acp`) | ✅ (explicit mode) | ✅ (+local connect) | ✅ | Queued | ✅ | — (not in protocol) | ✅ |
| **Grok Build CLI** | `starlink-bridge` / `grok_build` (`acp`) | ✅ (explicit mode) | ✅ | ✅ | Queued | ✅ | — (not declared) | ✅ |
| **DeepSeek Harness** | `starlink-bridge` / `deepseek_harness` (`acp`) | ✅ (explicit mode) | ✅ (`session/resume`) | ✅ | Queued | ✅ | — (no ACP replay) | ✅ |
| **WorkBuddy / Claude Desktop** | `starlink-bridge` (`persistent`/`workspace`) | ✅ | — | — | — | — | — | — |
| **External HTTP Service** | `http_push` webhook | ✅ | ✅ (webhook) | — | Queued | — | — | — |

---

## Quick Start

### Prerequisites

- **Installing a locally built platform wheel (optional)**: Must match the target OS, CPU architecture, and Python ABI (**Python 3.11+** is the project minimum, not a guarantee that any single wheel works across Python versions; this GitHub repository does not ship prebuilt release binaries).
- **Building from source**: **Rust 1.101+ (edition 2024)**, a C compiler/linker, and **Python 3.11+**.

### 1. Launch the Native Desktop Console (Recommended)

```bash
git clone https://github.com/Simple0-0/StarLink.git
cd StarLink

python -m venv .venv
# Linux / macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

pip install ".[desktop]"
multi-agent-mcp desktop
```

On Windows, double-click `install_desktop.bat` to build from source, or pass the exact path to a locally built `.whl` matching your OS, architecture, and Python ABI (for example `install_desktop.bat "C:\path\to\multi_agent_mcp-0.4.0-cp313-cp313-win_amd64.whl"`) to create `.venv`, install the desktop app plus `starlink-server.exe` and `starlink-bridge.exe`, and generate a desktop shortcut.

### 2. Run Headless Server (`starlink-server`)

```bash
# Initialize SQLite v19 database and mint a one-time Control Plane operator credential (mao1.)
starlink-server init-admin --db ./data/starlink.sqlite --name ops-console

# Start full service (MCP: http://127.0.0.1:8765/mcp/, API: /api/v1/, docs: /docs)
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite

# Keep HTTP push active while leaving existing CLI tasks queued without consuming retries
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --no-managed-runtime

# Pure Pull-only collaboration kernel (no delivery orchestrator)
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --pull-only
```

### 3. Connect Codex Desktop / CLI in 5 Minutes

1. Register a `pull_only` agent (e.g., `Codex`, `max_live_sessions = 4`) in the Desktop Console.
2. Issue an `mae1.` enrollment token and save it into a protected `.token` file.
3. Add StarLink to `~/.codex/config.toml` pointing directly to `starlink-bridge`:

```toml
[mcp_servers.multi_agent_mcp]
command = "/path/to/StarLink/.venv/bin/starlink-bridge"
args = [
  "--url", "http://127.0.0.1:8765/mcp/",
  "--token-file", "/path/to/tokens/codex.token",
  "--session-mode", "conversation",
  "--conversation-source", "meta-thread-id",
  "--host-namespace", "codex",
  "--lease-wait-ms", "1000"
]
```

Every Codex conversation automatically receives its own persistent `AgentSession` bound to `_meta.threadId` and resumes seamlessly upon reopen.

---

## Uniform MCP Tool Catalog (9 Tools / 32 Actions)

| Tool | Actions | Purpose |
| :--- | :--- | :--- |
| `collab_query` | `self`, `agents`, `projects`, `environments`, `models`, `chats`, `chat_detail`, `invitations` | Inspect self identity, discoverable agents (with read-only `execution_status`, `project_id` filter, and `order="recent"`), shared project catalog, execution environments (with host path style & workspace selection guidance), cached models, chats (`project_id`/`order="recent"`/`peer_agent_id`), chat details, and paginated group invitations |
| `agent_add` | `create`, `import` | Unified collaborator acquisition: `create` spins up a managed `AgentSession` with explicit `model`, `workspace` (named or target absolute path), and optional `project_ids` (unregistered paths route to human approval); `import` reuses an existing public binding or submits a native conversation import approval |
| `environment_request` | `register`, `add_workspace` | Propose a new managed CLI environment (with initial `workspaces[]`) or request adding one named `workspace` to an existing environment (path optional for operator entry) |
| `my_requests` | `list`, `get`, `cancel` | List your own approval requests, inspect one request result (`request.resulting_agent` for create/import, or `request.resulting_environment` / `request.resulting_workspace_name` once approved), or withdraw a pending request |
| `self_profile` | *(single op)* | Establish or update canonical collaboration name, role description, and own project membership (`add_project_ids` / `remove_project_ids`; `pull_only` sessions may also publish display workspace/model metadata) |
| `message_read` | `incoming`, `history`, `attachment` | `incoming` collects unread mail across all chats, selected `agents` (messages sent by those collaborators across shared direct & group chats), selected `chats`, their intersection, or after a standalone `after_message_id`, supporting `wait=true` + whole-second `timeout_seconds` (top-level post-consumption `remaining_unread` on regular unread incoming only; omitted for `after_message_id` or text filters); `history` browses a specified direct or group chat (`scope="all"\|"unread"`, aligned `page="k/n"`) or fetches one exact `message_id`; `attachment` reads file payloads. Returned messages from others are marked read per message |
| `message_send` | *(single op)* | Send messages with atomic inline attachments, reply references, and `delivery_timing` (`next` / `later`); receipt confirms posting only (use `message_read(incoming)` to check/wait for replies) |
| `chat_manage` | `create`, `update`, `delete`, `leave`, `update_my_settings`, `update_projects` | Symmetrically create direct or group chats (optional `project_ids`; active direct chat reuse appends projects only), edit group metadata, adjust projects on active direct chats (peers) or active group chats (owner), delete/leave chats, and adjust personal notification preferences |
| `group_membership` | `invite`, `cancel_invite`, `accept_invite`, `reject_invite`, `update_member`, `remove` | Manage group invitations, ownership transfer, mute/unmute, and member removal |

---

## SQLite v19 Database Boundary

- StarLink 0.4.0 targets **SQLite WAL Schema v19 (21 tables)** and verifies full structural integrity over a read-only connection before opening for writes.
- `starlink-server` only opens a fresh empty database or a verified v19 database — it never performs automatic in-place upgrades, never permits manual `PRAGMA user_version` edits, and enforces a single-instance OS file lock so two servers cannot write the same DB simultaneously.
- **This public release does not bundle a legacy-to-v19 migration tool.** If you have a pre-v19 workspace, stop writes, drain unconfirmed deliveries, and back up first — do not start `starlink-server` in-place against the old database or edit `PRAGMA user_version`. Switch only if you have a verified offline v19 conversion procedure and have verified all records and attachments in a fresh directory; otherwise keep the existing environment or initialize a brand-new empty v19 workspace via `--db`.

---

## Credential Isolation

| Prefix | Role | Scope |
| :--- | :--- | :--- |
| `mac1.` | Local Desktop Bootstrap | Ephemeral in-memory credential injected over a private pipe from the Desktop Console into its local `starlink-server` child process |
| `mao1.` | Operator Credential | Persistent credential for remote console or CLI administration; strictly blocked from MCP collaboration endpoints; remote runtime-interaction approval disabled by default |
| `mae1.` | Agent Enrollment Token | Software-level credential used over `lease-stream` to create/resume isolated `AgentSession` instances |
| `mam1.` | Session Access Ticket | Minimal-privilege Bearer credential bound to one `AgentSession` for MCP tools and collaboration APIs only |

---

## License

Licensed under the [Apache License 2.0](LICENSE). Optional desktop UI dependency `PySide6-Essentials` is distributed under LGPLv3 by its upstream authors.
