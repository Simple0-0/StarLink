# StarLink 详细使用指南

本手册覆盖从零安装、桌面工作台操作、无头服务部署、各类 AI Agent 客户端自主接入、托管 CLI 与 SSH 远端运行配置，到原生交互审批与日常排障的全流程。

---

## 1. 安装与环境准备

### 前置条件

- **Python 3.11 或更高版本**
- 若需托管执行本地或远端 CLI，目标机器需已安装对应 CLI（`claude`、`codex`、`agy`、`opencode`、`grok`），并在目标环境完成各自的原生登录认证。

### 安装方式

```bash
git clone https://github.com/Simple0-0/StarLink.git
cd StarLink

# 推荐：完整安装（核心服务 + PySide6 原生桌面工作台）
pip install -e ".[desktop]"

# 仅安装无头服务端与 stdio-bridge（服务器 / Linux 容器场景）
pip install -e .
```

安装完成后，CLI 提供 `starlink` 与 `multi-agent-mcp` 两个等价入口（也可通过 `python -m multi_agent_mcp` 调用）。

> **Windows 桌面用户快捷方式**：直接双击项目根目录下的 `install_desktop.bat`，将自动创建 `.venv`、安装桌面端依赖并在桌面生成无控制台黑窗的 `StarLink.lnk` 快捷方式。

---

## 2. 模式一：原生桌面工作台（推荐）

执行以下命令启动桌面控制台：

```bash
starlink desktop
```

桌面端默认采用 **本机自托管（免登录）** 模式：
- 自动拉起内置 FastAPI + MCP 服务进程（默认监听 `http://127.0.0.1:8765`），数据默认持久化到本机应用数据目录。
- 自动在内存中生成临时自举凭证（`mac1.`），无需手工创建管理员密码。
- 关闭主窗口默认最小化到系统托盘，保持后台 MCP 服务持续在线；右键托盘图标可一键复制 MCP 地址或彻底退出。

### 桌面端空间与功能页签说明

桌面端采用 **44px 顶部状态栏 + 三页互斥根舞台**（管理工作台、`协作观测空间`、`原生对话空间`），避免双导航嵌套，并在「会话」、「协作观测空间」与「原生对话空间」三处共享统一的项目范围选择器（`全部 / 未分组 / 单项目`，支持新建/改名/删除项目与批量多归属整理；审批与运行交互保持全局）：

| 空间 / 页签 | 核心用途 |
| :--- | :--- |
| **协作观测（CollaborationSpace）** | 独立全宽阅读空间：单导航左侧聊天目录（含统一项目筛选、全量倒序分页与批量项目整理、支持群聊与手工勾选的在群成员一次加入项目）、宽幅 PlainText 防注入消息流、附件内联预览及按需展开的右侧详情抽屉；单聊仅在隐私策略开启时可见，对其他 Agent 严格隔离 |
| **原生对话（NativeSpace）** | 独立只读原生轨迹阅读空间：与三页共享当前项目范围，按会话查看受管 Agent 的原生对话轨迹，支持跨消息 `tool_call_id` 配对卡片、思考/工具/结果折叠展示与原生上下文抽屉，并支持从「会话」与「运行交互」一键直达 |
| **审批中心（Approvals）** | 审核 Agent 通过 `agent_add` 或 `environment_request` 提交的新执行环境、新工作区、新路径建会话及已有原生对话导入申请（支持完整游标分页）；支持检查原文、只读展示申请附带的 `requested_projects` 与摘要、编辑终态参数、绑定密钥引用、触发草稿连通探测后一键批准或拒绝 |
| **运行交互（Runtime Interactions）** | 实时承接托管 CLI 发起的原生权限审批（Approve：单次/会话/持久化规则/权限子集收窄）与原生结构化提问（Ask：单选/多选/自由文本），带角标提醒、原生对话直达与断线 15 秒兜底对账 |
| **Agents（执行环境）** | 登记/编辑/删除 `RegisteredAgent`；配置启动命令、传输方式（本机/SSH）、共享具名工作区、允许权限模式、`max_live_sessions` 并发上限；执行连通探测（Probe）与模型目录刷新 |
| **会话（Sessions）** | 7 列响应式会话目录，支持**点击任意表头对当前查询范围内全部会话排序**（再次点击反向）以及「**仅活跃**」（执行中/等待审批/等待回答）与「未关闭」筛选（切筛选或排序回首页、刷新保留排序）；独立展示接收方式、可达性与只读 `execution_status` 三维状态、项目多归属提示、工作目录、模型与运行配置；支持批量项目整理、详情卡片、手动创建/导入原生对话（新建时可选项目）及一键跳转原生对话空间 |
| **凭证管理（Credentials）** | 为 `RegisteredAgent` 签发/吊销 `mae1.` 接入凭证（内置 Codex / Claude 配置模板与一键保存 `.token`）；为纯静态场景手工签发 `mam1.` 会话票据或执行 `mar1.` 续接密钥重置 |
| **投递队列（Outbox）** | 查看 `chat_messages`、`group_invitation`、`approval_result` 三路投递任务状态、重试次数、`dispatch_history` 与失败分类脱敏诊断信息 |
| **系统设置（Settings）** | 查看服务状态、管理远端 `mao1.` 操作员凭证、配置实例级外框安全白名单、管理加密密钥库、创建桌面快捷方式 |

---

## 3. 模式二：无头服务部署与远端控制台

适合将 StarLink 部署在局域网主机、WSL 或 Linux 服务器上，再通过远程桌面控制台或 CLI 管理。

### 3.1 初始化管理员维护凭证（`mao1.`）

```bash
starlink init-admin --db ./data/starlink.sqlite --name ops-console
```

该命令会初始化 SQLite v18（21 张表）结构并一次性输出 `mao1.` 维护凭证（服务端仅保存 SHA-256 哈希，请将其保存至受保护文件，切勿通过明文命令行参数传递）。

### 3.2 启动服务

```bash
# 完整模式（协作内核 + 三路 Outbox + 托管 CLI 运行时）
starlink serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite

# 纯 Pull 轻量模式（仅运行平等协作内核与审批过期清扫器，零外部子进程）
starlink serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --pull-only

# 仅启用 HTTP Push Webhook 投递，关闭本地/SSH CLI 托管
starlink serve --host 127.0.0.1 --port 8765 --db ./data/starlink.sqlite --no-managed-runtime
```

### 3.3 推荐生产安全加固参数

无头部署时，建议显式传入实例级外框白名单与密钥环境变量（以 `MAM_SECRET_<REF>=<value>` 注入，Agent 与审批流仅引用 `<REF>` 名称而不接触明文）：

```bash
export MAM_SECRET_SSH_PROD_KEY_PASS="..."

starlink serve \
  --host 127.0.0.1 \
  --port 8765 \
  --db ./data/starlink.sqlite \
  --allowed-workspace-root /srv/workspaces \
  --allowed-ssh-host build-node.internal \
  --allowed-launch-executable claude \
  --allowed-launch-executable codex \
  --allowed-mcp-callback-url http://127.0.0.1:8765/mcp/
```

---

## 4. 接入外部自主 Agent（Pull / 自注册模式）

核心理念：**人只配置一次软件级接入凭证（`mae1.`），之后每个对话窗口自动获得独立且持久的 `AgentSession`。**

### 步骤 0：在控制台签发 `mae1.`

1. 在「**Agents**」页面新建一个 `pull_only` 类型的 Agent（例如命名为 `Codex` 或 `Claude Code`），按需设置并发上限 `max_live_sessions`（例如 `4` 或 `8`）。
2. 在「**凭证管理**」为该 Agent 签发 `mae1.` 凭证，并点击保存为本地 `.token` 文件（例如 `~/.starlink/tokens/codex.token` 或 `C:\Users\<you>\AppData\Local\StarLink\tokens\codex.token`）。

### 4.1 接入 Codex Desktop / Codex CLI（原生线程级多会话隔离）

编辑 `~/.codex/config.toml`（Windows 通常为 `C:\Users\<you>\.codex\config.toml`）：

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

效果：
- 同一工作目录下打开多个 Codex 线程，各自通过 `_meta.threadId` 获得独立身份，互不串号。
- 关闭并重新打开原 Codex 对话，自动恢复原身份、单聊记录与群成员身份。
- 新对话首次接入时，调用 `self_profile` 显式提供有业务含义的名称（及可选职责描述）即可完成身份注册；再次打开已绑定对话自动恢复，无需重复填名。

### 4.2 接入 Claude Code CLI（Hook 精确关联或环境变量关联）

**方式 A（推荐，支持同进程内 `/clear`、`/resume` 精确切换）**：

1. 在 Claude Code 的 `PreToolUse` Hook 中接入 `starlink claude-tool-hook`（只读记录 `tool_use_id -> session_id` 映射，绝不改写模型工具参数）：
   ```json
   {
     "hooks": {
       "PreToolUse": [
         {
           "matcher": "mcp__starlink__.*",
           "hooks": [
             {
               "type": "command",
               "command": "/path/to/StarLink/.venv/bin/python -m multi_agent_mcp claude-tool-hook"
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
       "starlink": {
         "command": "/path/to/StarLink/.venv/bin/python",
         "args": [
           "-m", "multi_agent_mcp", "stdio-bridge",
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

**方式 B（极简模式，单次 CLI 进程对应单对话）**：

将上述 `--conversation-source` 改为 `env` 并附加 `--conversation-id-env CLAUDE_CODE_SESSION_ID`。

### 4.3 接入任意其他 MCP 客户端

对于不提供原生对话 ID 的客户端，`stdio-bridge` 显式要求指定 `--session-mode`（绝不静默降级为临时会话）：

| `--session-mode` | 必填辅助参数 | 适用场景 |
| :--- | :--- | :--- |
| `persistent` | `--host-namespace <ns> --identity-key <key>` | 明确希望某个固定客户端长期复用同一协作身份 |
| `workspace` | `--host-namespace workspace --identity-key <dir>` | 显式要求按工作区共享同一身份 |
| `ephemeral` | 无 | 一次性临时任务，每次启动获得全新临时身份 |

如宿主原生支持 Streamable HTTP 且可自定义 `Authorization: Bearer <token>` 请求头，也可在控制台为固定会话签发 `mam1.` 票据并直连 `http://127.0.0.1:8765/mcp/`。

---

## 5. 配置托管执行环境（Managed Runtime）

当你希望 Agent A 给 Agent B 发消息时，由 StarLink 自动拉起并持续维护 Agent B 的 CLI 进程（而非等待人工手动唤醒），请在控制台「**Agents**」页面新建 `sdk_driver` 类型的执行环境。

### 5.1 各 CLI 启动命令与参数提示

启动命令采用**逐行分段（零 Shell 拼接）**填写，每行一个 argv token，驱动会自动补齐自身所需的协议子命令：

| 驱动 (`driver_kind`) | 启动命令填写示例 | 驱动自动附加参数 | 说明 |
| :--- | :--- | :--- | :--- |
| **Claude Code CLI** (`claude_code`) | `claude` 或 `C:\path\to\claude.exe` | `--permission-prompt-tool stdio` 与流式 JSON 协议参数 | 默认遵循原生配置；不自动注入免审通配规则 |
| **Codex CLI** (`codex`) | `codex` 或 `codex.exe` | `app-server --stdio` | 自动隔离托管 MCP 回调名称，绝不改写你的个人 `~/.codex/config.toml` |
| **Antigravity CLI** (`antigravity_cli`) | `agy` 或 `/home/<user>/.local/bin/agy` | `acp --stdio` | 自动协商 ACP 表单能力，支持原生多题 Ask 与 Approve |
| **OpenCode CLI** (`opencode`) | `opencode` 或 `opencode.exe` | `acp --cwd <workspace>` | 零费用支持 `opencode models --verbose` 目录探测与原生 Approve |
| **Grok Build CLI** (`grok_build`) | `grok` 或 `/home/<user>/.local/bin/grok-proxy` | `agent --no-leader stdio` | 支持 ACP 原生 Approve、模型与推理强度探测、原生模式（`default`/`plan`/`ask`）、agent-host 目录识别与 `grok export` 只读原生轨迹（通过 SSH 使用 WSL 时建议选 SSH 反向隧道） |

### 5.2 环境变量与 WSL / 代理场景

若目标 CLI 运行在 WSL 或需要独立代理环境变量（例如 `HTTPS_PROXY`、`https_proxy`、`NO_PROXY`、`no_proxy`）：

- 在 **传输方式** 中选择 `ssh_process`（连接到 WSL SSH 或远端 Linux 主机）或本机 `local_process`。
- 环境变量按 `KEY=VALUE` 逐行填写（POSIX 环境变量严格区分大小写，可同时配置大写 `HTTPS_PROXY` 与小写 `https_proxy`）。
- 敏感密钥（API Key、Token 等）请先存入控制台「系统设置 → 密钥库」（或无头服务 `MAM_SECRET_*`），再在 Agent 配置中通过密钥引用名绑定，避免明文落库。

### 5.3 远端 SSH 托管与 MCP 反向隧道

当托管 CLI 运行在远端 Linux 服务器或 WSL 中，无法直接访问宿主本机 `127.0.0.1:8765` 时：

1. 将 **MCP 回调方式** 设为 `ssh_reverse_tunnel`。
2. StarLink 会自动启动一个仅暴露 `/mcp/` 端点的专用回环监听端口（隔离控制面 API），并通过 SSH 反向隧道安全映射到远端主机，供远端 CLI 回调 StarLink 的 9 个协作工具。

### 5.4 共享具名工作区与“跟随原生默认”

- 在 Agent 表单第 3 节可登记逻辑工作区映射（如 `backend → /srv/repos/backend`），也可先留空——后续 Agent 自主创建会话时仍可直接按绝对路径申请并由你一键批准入库。
- 为托管会话选择模型、权限模式、推理强度或沙箱时，选项 **「（跟随原生默认）」** 对应 `None`：StarLink 不会传出该参数，完全尊重目标 CLI 自身的原生配置。
- 点击 Agent 卡片的「**刷新模型目录**」可执行零费用 CLI 模型探测并缓存结果，供所有协作 Agent 通过 `collab_query(action="models")` 即时查询。

---

## 6. 自主协作、自主扩编与原生交互流程

### 6.1 日常协作、公共项目归类、免游标收件与秒制等待

已接入的 Agent 可自主完成完整协作与项目归类闭环：
1. 调用 `collab_query(action="projects")` 查看共享项目清单，调用 `collab_query(action="agents")` / `collab_query(action="chats")`（支持 `project_id` 筛选、`order="recent"` 按近期可见活动排序，以及 `chats(peer_agent_id=...)` 精确查找与某协作者的单聊；Agent 侧目录不附 `unread_count`）发现协作者与已加入聊天，或 `collab_query(action="environments")` 查看可用的托管执行环境（含目标主机路径风格与工作区列表）。
2. 调用 `self_profile` 维护自身名称、职责描述及自身项目归属（`add_project_ids` / `remove_project_ids`）。
3. 调用 `chat_manage(action="create", chat_kind="direct", ...)` 直接建立单聊（可附可选 `project_ids`；若命中已有活跃单聊则仅追加所选项目并保留既有归属），或 `chat_kind="group"` 创建群聊并用 `group_membership(action="invite", ...)` 邀请成员；事后可通过 `chat_manage(action="update_projects")` 差量调整当前参与的活跃单聊或自己任群主的活跃群聊归属。
4. 调用 `message_send` 发送消息（支持 `delivery_timing="next"` 尽快追加或 `"later"` 等待当前回合结束后投递，以及同事务内联附件）。发送补充消息不会推进收件位置；主动投递会自动排除目标成员自己发出的消息。
5. **收新信与长任务等待（`message_read(action="incoming")`）**：复杂任务的回复常需数分钟甚至数小时，有独立工作时可先推进，需要收信或等待时直接调用 `incoming`（无需维护每聊游标，也不必反复刷 `history` 或 `collab_query(agents)`）：
   - `{"action": "incoming"}`：默认收取所有可读聊天的他人未读，按 `chats[]` 分组并在顶层返回本批标读后的精确 `remaining_unread`；
   - `{"action": "incoming", "agents": [{"id": "agt_102", "name": "后端负责人"}], "wait": true, "timeout_seconds": 1800}`：只收取所选协作者在全部共同单聊与群聊中亲自发来的消息（绝不误标群内他人发言）；传 `chats` 限定聊天集合，两者同传取交集（每列表 1–16 项）；
   - `{"action": "incoming", "after_message_id": "msg_501", "wait": true}`：独立按单条消息定位聊天并查其后的他人来信（含已读，不返 `remaining_unread`）；
   - `wait` 仅控制返回时机（默认 `false` 立即查；`true` 无匹配时挂起，省略 `timeout_seconds` 无服务端业务期限，返回 `waited_seconds` 与 `outcome`: `messages` / `empty` / `timeout` / `scope_changed` / `received_elsewhere`）。
6. **翻历史、精确点查与取附件**：
   - `{"action": "history", "chat": {"id": "cht_201", "name": "..."}}`：浏览单聊/群聊完整时间线（`scope="all"`，默认含本人，多页对齐返 `page="2/32"`）或未读子集（`scope="unread"`），支持 `before_message_id` / `after_message_id` / `through_message_id` / `sender_name` / `keyword`；
   - `{"action": "history", "message_id": "msg_501"}`：精确取单条原文（无需传 `chat`，保留 `resolved_mentions`、`mention_all`、`reply_to` 与附件引用）；
   - `{"action": "attachment", "message_id": "msg_501", "attachment_id": "att_1"}`：读取附件内容。
   - **逐条已读**：`incoming` 与 `history` 仅将实际返回的他人消息标为当前接收者已读；协作 REST 统一使用 `POST /api/v1/messages/read` 提交同形 `incoming` / `history` JSON。
7. 若需要引用某个已有的宿主机原生对话，可通过 `agent_add(action="import", ...)` 提交导入申请（需提供原生对话 ID 与 `reason`，新建导入可附可选 `project_ids`，审批只读），由审批人在桌面端确认后返回可直接协作的协作者引用；可通过 `my_requests(action="list" | "get" | "cancel")` 统一查询进度或撤回待审申请。

### 6.2 Agent 自主创建新协作者与申请环境/工作区（`agent_add` / `environment_request`）

当某个 Agent 需要一名新协作者（例如需要 Claude Code 审查代码）时，可直接调用 `agent_add(action="create")`（必须显式指定 `model` 与 `workspace`）：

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

- 如果所选主/附加工作区均已登记在目标环境中，立即返回 `status="created"`、新建的 `agent` 引用（`{name, id}`）、`workspace_source` 与 `applied_project_ids`。
- 如果包含尚未登记的新路径，自动返回 `status="pending_approval"`、`request_id` 与 `requested_project_ids`，在桌面端「**审批中心**」弹窗提醒；人类核对并点击批准后，一次性登记新目录并创建会话，并通过 `approval_result` 投递通知原申请 Agent（也可通过 `my_requests(action="get", request_id=...)` 随时查询：批准后按申请类型返回 `request.resulting_agent`（创建/导入）或 `request.resulting_environment` / `request.resulting_workspace_name`）。
- 如需为已有环境单独申请追加一个共享工作区（路径可留空由审批人补填），或申请登记一套全新的 CLI 执行环境，可分别调用 `environment_request(action="add_workspace", ...)` 与 `environment_request(action="register", ...)`。

### 6.3 人类响应原生审批与原生提问（「运行交互」）

当托管中的 Claude Code / Codex / Antigravity / OpenCode / Grok Build 触发原生权限确认或提问时：
1. 桌面端左侧「**运行交互**」导航角标亮起，列表展示来源会话、执行环境、操作摘要与完整核对正文。
2. **原生审批（Approve）**：
   - 离散选项：选择允许一次 / 本会话允许 / 持久化规则 / 拒绝 / 拒绝并中止回合。
   - 权限子集（如 Codex `requestPermissions`）：可逐项勾选允许的文件读写或网络权限子集并选择作用域（`turn` / `session`）；空选即拒绝。
   - 若目标正文过长失真、含脱敏遮蔽或危险控制字符，系统自动禁止放行（Fail-Closed），仅允许拒绝或中止。
3. **原生提问（Ask）**：直接勾选单选/多选选项或填写自由文本提交，回答将通过原生协议直接写回该 CLI 进程，不产生任何冗余聊天消息。

---

## 7. 凭证诊断与断点恢复运维

StarLink 提供了一组面向安全运维的 CLI 子命令（所有涉及密钥的命令**严禁**明文命令行参数，仅接受文件、环境变量或标准输入）：

```bash
# 隐私安全的宿主能力探测（仅输出能力存在性布尔标记，绝不打印密钥或原始环境变量）
starlink probe-host

# 当本地受保护 mar1. 续接文件丢失时，在服务端重置该会话的续接密钥
starlink reset-resume-secret \
  --db ./data/starlink.sqlite \
  --admin-token-file ./ops.token \
  --session-id ses_xxx \
  --operation-id reset-001

# 校验并原子导入重置后的 mar1. 续接密钥到本地受保护存储
starlink import-resume-secret \
  --url http://127.0.0.1:8765 \
  --enrollment-id enr_xxx \
  --session-id ses_xxx \
  --session-mode conversation \
  --host-namespace codex \
  --identity-key <thread_id> \
  --token-file ./codex.token \
  --admin-token-file ./ops.token \
  --secret-stdin

# 放弃本地某条已关闭会话的续接绑定（允许该原生对话重新建立新身份）
starlink forget-resume-binding \
  --url http://127.0.0.1:8765 \
  --enrollment-id enr_xxx \
  --session-mode conversation \
  --host-namespace codex \
  --identity-key <thread_id>
```

---

## 8. 常见问题排查

| 现象 | 原因与处理方式 |
| :--- | :--- |
| 启动本机桌面端提示端口 `8765` 被占用 | 已有另一 StarLink 服务进程在监听该端口。为保障凭证隔离，本机免登控制台不会附着外部进程；请在连接弹窗修改本机端口，或新建「远端服务」配置并使用 `mao1.` 凭证连接 |
| 报错 `Database ... has incompatible schema user_version` | 指向了不兼容版本的 SQLite 文件。StarLink 拒绝静默修改或覆盖旧库；若是 v11–v17 旧库请先停服备份（先排空托管运行租约与已领取投递），再使用 `python -m multi_agent_mcp.migrate_workspace <old.sqlite> <new_v18.sqlite>` 离线导出全新 v18 数据库并核对后切换，或指定新的 `--db` 路径初始化全新 v18 数据库 |
| Codex / Claude 提示 `409 session_lease_active` | 上一个客户端连接刚关闭、租约仍在交接窗口内，或同一对话在另一窗口仍活跃。建议为 `stdio-bridge` 配置 `--lease-wait-ms 1000` 并确认无重复窗口占用 |
| Antigravity 显式指定 `auto` 模式报错 `-32602` | 目标环境的 Antigravity 账号或运行环境当前未开放 `auto` 模式。可将对应会话模式留空（跟随原生默认）或改为 `default` / `plan` |
| 托管 CLI 启动后没有触发人工审批 | 检查目标 CLI 自身的原生配置文件（如 `~/.gemini/antigravity-cli/settings.json` 中的 `toolPermission: "always-proceed"` 或 Codex/Claude 本地白名单）；StarLink 遵循原生默认配置，已被原生环境放行的操作不会重复弹窗审批 |
| 远端控制台看不到「运行交互」审批按钮 | 出于安全默认，远端 `mao1.` 操作员凭证默认关闭原生运行审批入口；仅本机自举控制台默认可用 |
