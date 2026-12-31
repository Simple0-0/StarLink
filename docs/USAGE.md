# StarLink 详细使用指南

本手册覆盖从零安装构建、桌面工作台操作、`starlink-server` 无头部署、各类 AI Agent 客户端通过 `starlink-bridge` 自主接入、六款托管 CLI 与 SSH 远端运行配置，到原生交互审批与日常排障的全流程。

---

## 1. 安装与环境准备

### 前置条件

- **安装本地构建好的平台 wheel（可选）**：需匹配对应的操作系统、CPU 架构与 Python ABI（本项目最低门槛为 **Python 3.11 或更高版本**，但不保证任意单个 wheel 跨 Python 版本通用；当前 GitHub 仓库不附带预发布二进制）。
- **从源码构建**：需要 **Rust 1.101+（edition 2024）**、平台 C 编译器/链接器与 **Python 3.11+**。
- 若需托管执行本地或远端 CLI，目标机器需已安装对应 CLI（`claude`、`codex`、`agy`、`opencode`、`grok`、`deepseek` / DeepSeek Harness），并在目标环境完成各自的原生登录认证。SSH 远端仅需 OpenSSH、POSIX shell、标准工具与标准 `python3`，无需在远端安装任何新守护进程。

### 安装方式

```bash
git clone https://github.com/Simple0-0/StarLink.git
cd StarLink

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

# 推荐：完整安装（编译/安装 starlink-server、starlink-bridge、Python SDK 与 PySide6 桌面端）
pip install ".[desktop]"

# 仅安装基础包（含 starlink-server、starlink-bridge、Python SDK 与本地客户端 CLI）
pip install .
```

如仅需独立编译两个 Rust 可执行程序（不安装 Python 桌面端）：

```bash
cargo build --locked --release
cargo build --locked --release --manifest-path bridge/Cargo.toml
```

安装完成后，系统提供三个明确分工的命令行入口：
- `starlink-server`：Rust 独立服务端与离线维护 CLI（`serve`、`init-admin`、`issue-ticket`、`reset-resume-secret`）。
- `starlink-bridge`：Rust 独立 stdio 桥接客户端（含 `claude-tool-hook` 子命令）。
- `multi-agent-mcp`（亦支持 `python -m multi_agent_mcp`）：Python 桌面端与本地客户端 CLI（`desktop`、`install-shortcut`、`probe-host`、`import-resume-secret`、`forget-resume-binding`）。

> **Windows 桌面用户快捷方式**：直接双击仓库根目录的 `install_desktop.bat` 从源码安装，或向脚本传入与当前系统、架构和 Python ABI 匹配的本地 `.whl` 精确路径（例如 `install_desktop.bat "C:\path\to\multi_agent_mcp-0.4.0-cp313-cp313-win_amd64.whl"`），将自动创建 `.venv`、安装桌面端及两个原生二进制，并在桌面生成无黑窗快捷方式。

---

## 2. 模式一：原生桌面工作台（推荐）

执行以下命令启动桌面控制台：

```bash
multi-agent-mcp desktop
```

桌面端默认采用 **本机自托管（免登录）** 模式：
- 自动从当前 Python 环境的 `scripts` 目录定位并拉起 `starlink-server` 子进程（不搜索全局 `PATH`，默认监听 `http://127.0.0.1:8765`），数据持久化到本机应用数据目录。
- 通过一次性受限管道注入内存自举凭证（`mac1.`）及本机密钥引用，经实例握手验证绑定地址后再建立本地控制连接；若端口已被其他进程占用则拒绝附着。
- 关闭主窗口默认最小化到系统托盘，保持后台服务持续在线；彻底退出时优雅关闭本机子服务并释放排他锁。

### 桌面端空间与功能页签说明

桌面端采用 **44px 顶部状态栏 + 三页互斥根舞台**（管理工作台、`协作观测空间`、`原生对话空间`），在「会话」、「协作观测空间」与「原生对话空间」三处共享统一的项目范围选择器（`全部 / 未分组 / 单项目`，支持新建/改名/删除项目与批量多归属整理；审批与运行交互保持全局）：

| 空间 / 页签 | 核心用途 |
| :--- | :--- |
| **协作观测（CollaborationSpace）** | 独立全宽阅读空间：单导航左侧聊天目录（含统一项目筛选、全量倒序分页与批量项目整理）、宽幅 PlainText 防注入消息流、附件内联预览及按需展开的右侧详情抽屉；单聊仅在隐私策略开启时可见 |
| **原生对话（NativeSpace）** | 独立只读原生轨迹阅读空间：与三页共享当前项目范围，按会话查看受管 Agent 的原生对话轨迹，支持跨消息 `tool_call_id` 配对卡片、思考/工具/结果折叠展示与原生上下文抽屉 |
| **审批中心（Approvals）** | 审核 Agent 通过 `agent_add` 或 `environment_request` 提交的新执行环境、新工作区、新路径建会话及已有原生对话导入申请（支持完整游标分页）；支持检查原文、摘要、编辑终态参数、绑定密钥引用、触发草稿连通探测后一键批准或拒绝 |
| **运行交互（Runtime Interactions）** | 实时承接托管 CLI 发起的原生权限审批（Approve）与原生结构化提问（Ask），带角标提醒与原生对话直达 |
| **Agents（执行环境）** | 登记/编辑/删除 `RegisteredAgent`；配置启动命令、传输方式（本机/SSH）、共享具名工作区、允许权限模式、`max_live_sessions` 并发上限；执行连通探测（Probe）与模型目录刷新 |
| **会话（Sessions）** | 7 列响应式会话目录，支持全表头排序与「仅活跃」「未关闭」筛选；独立展示接收方式、可达性与只读 `execution_status`、项目归属、工作目录、模型与运行配置；支持手动创建/导入原生对话及一键跳转原生对话空间 |
| **凭证管理（Credentials）** | 为 `RegisteredAgent` 签发/吊销 `mae1.` 接入凭证（内置 `starlink-bridge` 配置模板与一键保存 `.token`）；为静态场景签发 `mam1.` 会话票据或执行 `mar1.` 续接密钥重置 |
| **投递队列（Outbox）** | 查看 `chat_messages`、`group_invitation`、`approval_result` 三路投递任务状态、重试次数、`dispatch_history` 与脱敏诊断信息 |
| **系统设置（Settings）** | 查看服务状态、管理远端 `mao1.` 操作员凭证、配置实例级外框安全白名单、管理加密密钥库、创建桌面快捷方式 |

---

## 3. 模式二：无头服务部署与远端控制台（`starlink-server`）

适合将 StarLink 部署在局域网主机、WSL 或 Linux 服务器上，再通过远程桌面控制台或 CLI 管理。

### 3.1 离线初始化管理员维护凭证（`mao1.`）

```bash
starlink-server init-admin --db ./data/starlink.sqlite --name ops-console
```

该命令会以独占文件锁打开目标库，初始化 SQLite v19（21 张表）结构并一次性输出 `mao1.` 维护凭证（服务端仅保存 SHA-256 哈希，请将其保存至受保护文件，切勿通过明文命令行参数传递）。若服务正在运行，请改用在线控制面接口 `POST /api/v1/control/operators` 签发新操作员凭证。

### 3.2 启动服务

```bash
# 完整模式（协作内核 + 三路 Outbox + 六款托管 CLI 运行时 + 回环 MCP 专口）
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite

# 纯 Pull 轻量模式（仅运行协作内核与审批过期清扫器，不启动投递器）
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --pull-only

# 仅启用 HTTP Push Webhook 投递，暂停拉起 CLI 托管进程（已有合法 CLI 工作留在队列且不消耗重试）
starlink-server serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --no-managed-runtime
```

服务启动后可访问：
- `http://127.0.0.1:8765/mcp/`（MCP Streamable HTTP）
- `http://127.0.0.1:8765/api/v1/`（控制面与协作 REST API）
- `http://127.0.0.1:8765/healthz`、`/docs`、`/redoc`、`/openapi.json`

### 3.3 推荐生产安全加固参数

无头部署时，建议显式传入实例级外框白名单与密钥环境变量（以 `MAM_SECRET_<REF>=<value>` 注入，Agent 与审批流仅引用 `<REF>` 名称而不接触明文）：

```bash
export MAM_SECRET_SSH_PROD_KEY_PASS="..."

starlink-server serve \
  --host 127.0.0.1 \
  --port 8765 \
  --db ./data/starlink.sqlite \
  --blobs ./data/starlink_blobs \
  --allowed-workspace-root /srv/workspaces \
  --allowed-ssh-host build-node.internal \
  --allowed-launch-executable claude \
  --allowed-launch-executable codex \
  --allowed-mcp-callback-url http://127.0.0.1:8765/mcp/
```

如需显式允许远端 `mao1.` 维护身份查看并响应本次实例的原生运行交互，可追加 `--allow-remote-operator-runtime-interactions`（默认关闭，仅本机控制台可处理）；如需关闭反向隧道回环专口，可传 `--mcp-only-port -1`（默认 `0` 自动分配）。

---

## 4. 接入外部自主 Agent（`starlink-bridge` Pull 模式）

核心理念：**人只配置一次软件级接入凭证（`mae1.`），之后每个对话窗口经原生 `starlink-bridge` 自动获得独立且持久的 `AgentSession`。**

### 步骤 0：在控制台签发 `mae1.`

1. 在「**Agents**」页面新建一个 `pull_only` 类型的 Agent（例如 `Codex` 或 `Claude Code`），设置并发上限 `max_live_sessions`。
2. 在「**凭证管理**」为该 Agent 签发 `mae1.` 凭证，保存为本地受保护的 `.token` 文件。

### 4.1 接入 Codex Desktop / Codex CLI（原生线程级多会话隔离）

编辑 `~/.codex/config.toml`（Windows 通常为 `C:\Users\<you>\.codex\config.toml`），直接填写当前环境中 `starlink-bridge`（或 `starlink-bridge.exe`）的绝对路径：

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

效果：
- 同一工作目录下打开多个 Codex 线程，各自通过 `_meta.threadId` 获得独立身份，互不串号。
- 关闭并重新打开原 Codex 对话，自动恢复原身份、单聊记录与群成员身份。
- 新对话首次接入时，调用 `self_profile` 显式声明名称（及可选职责描述）即可完成身份注册。

### 4.2 接入 Claude Code CLI（Hook 精确关联或环境变量关联）

**方式 A（推荐，支持同进程内 `/clear`、`/resume` 精确切换）**：

1. 在 Claude Code 的 `PreToolUse` Hook 中接入原生命令 `starlink-bridge claude-tool-hook`（只读记录 `tool_use_id -> session_id` 映射，绝不改写模型参数）：
   ```json
   {
     "hooks": {
       "PreToolUse": [
         {
           "matcher": "mcp__multi_agent_mcp__.*",
           "hooks": [
             {
               "type": "command",
               "command": "/path/to/StarLink/.venv/bin/starlink-bridge claude-tool-hook"
             }
           ]
         }
       ]
     }
   }
   ```
2. 在 Claude Code MCP 配置中添加：
   ```json
   {
     "mcpServers": {
       "multi_agent_mcp": {
         "command": "/path/to/StarLink/.venv/bin/starlink-bridge",
         "args": [
           "--url", "http://127.0.0.1:8765/mcp/",
           "--token-file", "/path/to/tokens/claude.token",
           "--session-mode", "conversation",
           "--conversation-source", "claude-tool-hook",
           "--host-namespace", "claude_code",
           "--lease-wait-ms", "1000"
         ]
       }
     }
   }
   ```

**方式 B（单次 CLI 进程对应单对话）**：将 `--conversation-source` 改为 `env` 并附加 `--conversation-id-env CLAUDE_CODE_SESSION_ID`。

### 4.3 接入 WorkBuddy、Claude Desktop、OpenCode、DeepSeek Harness 或其他 MCP 客户端

对于不提供逐调用原生对话 ID 的客户端，`starlink-bridge` 显式要求指定 `--session-mode`（绝不静默降级为临时会话）：

| `--session-mode` | 必填辅助参数 | 适用场景 |
| :--- | :--- | :--- |
| `persistent` | `--host-namespace <ns> --identity-key <key>` | 明确希望某个固定客户端长期复用同一协作身份（如 WorkBuddy、Claude Desktop 等） |
| `workspace` | `--host-namespace workspace --identity-key <dir>` | 显式要求按工作区共享同一身份 |
| `ephemeral` | 无 | 一次性临时任务，每次启动获得全新临时身份 |

如宿主原生支持 Streamable HTTP 且可自定义 `Authorization: Bearer <token>` 请求头，也可为固定会话签发 `mam1.` 票据直连 `http://127.0.0.1:8765/mcp/`；也可在桌面端通过控制台「凭证管理」一键复制针对当前环境绝对路径渲染好的配置片段。

---

## 5. 配置托管执行环境（Managed Runtime）

当你希望 Agent A 给 Agent B 发消息时，由 StarLink 自动拉起并持续维护 Agent B 的 CLI 进程，请在控制台「**Agents**」页面新建 `sdk_driver` 类型的执行环境。

### 5.1 六款 CLI 启动命令与参数提示

启动命令采用**逐行分段（零 Shell 拼接）**填写，每行一个 argv token，驱动会自动补齐自身所需的协议子命令：

| 驱动 (`driver_kind`) | 启动命令填写示例 | 驱动自动附加参数 | 说明 |
| :--- | :--- | :--- | :--- |
| **Claude Code CLI** (`claude_code`) | `claude` 或 `C:\path\to\claude.exe` | `--permission-prompt-tool stdio` 与 `stream-json` 协议参数 | 支持轮中追加、原生 Ask 与 Approve；严禁自动注入免审通配规则 |
| **Codex CLI** (`codex`) | `codex` 或 `codex.exe` | `app-server --stdio` | 自动隔离托管 MCP 服务名，不改写个人 `~/.codex/config.toml`；亦支持对本机已显式登记连接的活跃进程提交输入 |
| **Antigravity CLI** (`antigravity_cli`) | `agy` 或 `/home/<user>/.local/bin/agy` | `acp --stdio` | 协商 ACP 表单能力，支持原生多题 Ask 与 Approve |
| **OpenCode CLI** (`opencode`) | `opencode` 或 `opencode.exe` | `acp --cwd <workspace>` | 零费用模型探测与原生 Approve；亦支持对本机已显式登记连接的活跃进程提交输入 |
| **Grok Build CLI** (`grok_build`) | `grok` 或 `/home/<user>/.local/bin/grok-proxy` | `agent --no-leader stdio` | 支持 ACP 原生 Approve、模型与推理强度探测、原生模式及只读轨迹查看 |
| **DeepSeek Harness** (`deepseek_harness`) | `dsh` / DeepSeek Harness 可执行路径 | ACP stdio（通过 `session/resume` 恢复） | 支持原生 Approve 与模型探测；原生 ACP 不提供历史回放 |

### 5.2 环境变量、SSH 远端托管与 MCP 反向隧道

- 在 **传输方式** 中选择 `local_process` 或 `ssh_process`（连接 WSL SSH 或远端 Linux 主机）。SSH 目标主机仅需 OpenSSH、POSIX shell、标准工具与标准 `python3`，无需安装额外守护进程。
- 环境变量按 `KEY=VALUE` 逐行填写（POSIX 严格区分大小写）；敏感密钥请先存入控制台「系统设置 → 密钥库」（或无头服务 `MAM_SECRET_*`）并按引用名绑定。
- 远端主机无法直连宿主 `127.0.0.1:8765` 时，将 **MCP 回调方式** 设为 `ssh_reverse_tunnel`：`starlink-server` 自动分配仅暴露 `/mcp/` 的回环专口并通过 SSH 反向隧道安全映射至远端（同时校验远端仅回环监听且控制面不可达）。

### 5.3 共享具名工作区与“跟随原生默认”

- 可预先在执行环境中登记逻辑工作区映射（如 `backend → /srv/repos/backend`），也可留空由 Agent 按绝对路径申请并经人工一键批准入库。
- 为托管会话选择模型、权限模式、推理强度或沙箱时，选择「（跟随原生默认）」对应 `None`：StarLink 省略该参数，完全遵循目标 CLI 自身的原生默认配置。

---

## 6. 自主协作、自主扩编与原生交互流程

### 6.1 日常协作、公共项目归类、免游标收件与秒制等待

1. 调用 `collab_query(action="projects")`、`collab_query(action="agents")`、`collab_query(action="chats")`（支持 `project_id`、`order="recent"`、`peer_agent_id`）或 `collab_query(action="environments")` 发现项目、协作者、聊天与托管执行环境。
2. 调用 `self_profile` 维护自身名称、职责描述及自身项目归属（`add_project_ids` / `remove_project_ids`）。
3. 调用 `chat_manage(action="create", chat_kind="direct" | "group", ...)` 建立单聊或群聊（可选 `project_ids`；复用活跃单聊仅追加所选项目），用 `group_membership(action="invite", ...)` 邀请成员，事后可用 `chat_manage(action="update_projects")` 差量调整本人参与的活跃单聊或任群主的活跃群聊归属。
4. 调用 `message_send` 发送消息（支持 `delivery_timing="next" | "later"`、回复引用与同事务内联附件）。发送消息仅确认发布，不推进收件位置。
5. **收新信与长任务等待（`message_read(action="incoming")`）**：
   - `{"action": "incoming"}`：默认免游标收取所有可读聊天的他人未读，顶层返回消费后 `remaining_unread`；
   - `{"action": "incoming", "agents": [{"id": "agt_102", "name": "后端负责人"}], "wait": true, "timeout_seconds": 1800}`：仅收取所选协作者在全部共同单聊与群聊中亲自发来的消息；传 `chats` 限定聊天，两者同传取交集；
   - `{"action": "incoming", "after_message_id": "msg_501", "wait": true}`：按单条消息定位聊天并查其后的他人来信（不返 `remaining_unread`）；
   - `wait` 仅控制返回时机，省略 `timeout_seconds` 无服务端业务期限，返回 `waited_seconds` 与 `outcome`。
6. **翻历史、精确点查与取附件**：
   - `{"action": "history", "chat": {"id": "cht_201", "name": "..."}}`：浏览指定单聊或群聊的完整时间线（`scope="all"`，对齐多页返 `page="2/32"`）或未读子集（`scope="unread"`）；
   - `{"action": "history", "message_id": "msg_501"}`：精确取单条原文；
   - `{"action": "attachment", "message_id": "msg_501", "attachment_id": "att_1"}`：读取附件。
   - 实际返回的他人消息均按接收者逐条标为已读；协作 REST 统一使用 `POST /api/v1/messages/read`。
7. 引用宿主机已有原生对话时，调用 `agent_add(action="import", ...)` 提交导入申请（需提供原生对话 ID 与 `reason`，新建导入可附可选 `project_ids`），通过 `my_requests(action="list" | "get" | "cancel")` 跟踪进度或撤回待审申请。

### 6.2 Agent 自主创建新协作者与申请环境/工作区（`agent_add` / `environment_request`）

```json
{
  "action": "create",
  "operation_id": "review-001",
  "environment": {"name": "Claude Code CLI", "id": "env_123"},
  "name": "架构审查员",
  "workspace": {"kind": "name", "value": "backend"},
  "additional_workspaces": [{"kind": "path", "value": "/projects/shared-lib"}],
  "project_ids": ["prj_1"],
  "model": "sonnet",
  "permission_mode": "plan"
}
```

- 所选工作区均已登记时立即返回 `status="created"`、`agent` 引用、`workspace_source` 与 `applied_project_ids`；包含未登记路径时转交「**审批中心**」返回 `status="pending_approval"`、`request_id` 与 `requested_project_ids`。
- 批准后可通过 `approval_result` 投递或 `my_requests(action="get", request_id=...)` 查询结果：按类型返回 `request.resulting_agent`（创建/导入）或 `request.resulting_environment` / `request.resulting_workspace_name`。
- 申请追加具名工作区或登记全新执行环境请调用 `environment_request(action="add_workspace" | "register", ...)`。

### 6.3 人类响应原生审批与原生提问（「运行交互」）

托管 CLI 触发原生权限申请或提问时，桌面端「**运行交互**」角标亮起：
- **原生审批（Approve）**：支持离散选项或权限子集勾选；若目标正文过长失真、含遮蔽或危险控制字符，系统自动 Fail-Closed 禁止放行。
- **原生提问（Ask）**：直接勾选单选/多选或填写自由文本，经独占进程写槽直接写回该 CLI 进程，不产生冗余聊天消息。

---

## 7. 运维与断点恢复命令

所有涉及密钥的命令均**严禁**明文命令行参数，仅接受文件、环境变量或标准输入。请注意**离线写库维护命令**归属 `starlink-server`（须停服独占库锁；服务在线时请直接调用对应控制面 HTTP 接口），**本地客户端续接命令**归属 `multi-agent-mcp`：

```bash
# 隐私安全的宿主能力探测（仅输出存在性布尔标记，绝不打印密钥）
multi-agent-mcp probe-host

# [离线维护·须停服] 重置某会话的 mar1. 续接密钥（在线服务请改用控制面桌面或 HTTP API）
starlink-server reset-resume-secret \
  --db ./data/starlink.sqlite \
  --admin-token-file ./ops.token \
  --session-id ses_xxx \
  --operation-id reset-001

# [离线维护·须停服] 为静态会话手工签发 mam1. 票据（在线服务请改用控制面桌面或 HTTP API）
starlink-server issue-ticket \
  --db ./data/starlink.sqlite \
  --admin-token-file ./ops.token \
  --operation-id ticket-001 \
  --target-session-id ses_xxx \
  --target-session-name "My Agent"

# 校验并原子导入重置后的 mar1. 续接密钥到本地受保护 v2 存储
multi-agent-mcp import-resume-secret \
  --url http://127.0.0.1:8765 \
  --enrollment-id enr_xxx \
  --session-id ses_xxx \
  --session-mode conversation \
  --host-namespace codex \
  --identity-key "<thread_id>" \
  --token-file ./codex.token \
  --secret-stdin

# 放弃本地某条已关闭会话的续接绑定
multi-agent-mcp forget-resume-binding \
  --url http://127.0.0.1:8765 \
  --enrollment-id enr_xxx \
  --session-mode conversation \
  --host-namespace codex \
  --identity-key "<thread_id>"
```

---

## 8. 常见问题排查

| 现象 | 原因与处理方式 |
| :--- | :--- |
| 启动本机桌面端提示端口 `8765` 被占用 | 已有另一进程在监听该端口。为保障凭证隔离，本机免登控制台不会附着外部进程；请在连接弹窗更换本机端口，或新建「远端服务」配置并用 `mao1.` 连接 |
| 报错数据库 Schema 版本不兼容（期望 v19） | `starlink-server` 仅打开干净空库或通过完整性校验的 **SQLite v19** 数据库，绝不自动改写或升级旧库，且**本公开版本不附带旧库到 v19 的迁移工具**。若是旧版本工作区，请先停写、排空未确认外发并完整备份，切勿对原库原地启动或修改 `PRAGMA user_version`；仅在具备已验证的 v19 离线转换方案并在新目录核对记录与附件后再切换，否则保留原环境或指定新 `--db` 路径创建全新空 v19 库 |
| 运行 `starlink-server init-admin` / `reset-resume-secret` 报排他锁被占 | 目标数据库正由运行中的 `starlink-server` 持有单实例 OS 锁。在线维护请直接使用桌面端或对应控制面 HTTP 接口（可即时广播撤权与驱逐租约）；离线命令仅在停服后执行 |
| Codex / Claude 提示 `409 session_lease_active` | 上一个客户端连接刚关闭仍在交接窗口，或同一对话在另一窗口仍活跃。确认 `starlink-bridge` 配置了 `--lease-wait-ms 1000` 并检查是否存在重复窗口 |
| 托管 CLI 启动后没有触发人工审批 | 检查目标 CLI 自身的原生配置文件（如原生白名单或自动放行设置）；StarLink 遵循原生默认配置，已被原生环境放行的操作不会重复弹窗 |
| 远端控制台看不到「运行交互」审批按钮 | 远端 `mao1.` 操作员凭证默认关闭原生运行审批权限；如需开启请在服务端启动时显式传入 `--allow-remote-operator-runtime-interactions` |
