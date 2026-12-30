# StarLink 系统架构与设计理念

本文档阐述 **StarLink**（包名 `multi_agent_mcp`）的核心抽象思想、领域边界、凭证与租约模型、可靠投递机制、托管运行时与原生交互承接架构，以及严格的分层工程约束。

---

## 1. 核心设计哲学

StarLink 的设计始于一个与传统多 Agent 框架截然不同的定位：

> **StarLink 是独立多 Agent 的通信与能力中继枢纽，而非接管决策的强编排器。**  
> **中继层可以因权限、边界或一致性规则拒绝或暂停一条消息，但绝不替任何 Agent 决定下一步做什么。**

### 1.1 职责划分

| 职责方 | 负责范围 | 严禁越界 |
| :--- | :--- | :--- |
| **StarLink 服务核心** | 身份认证与租约、工具目录、单聊/群聊与成员权限、消息与附件事实、三路可靠投递、容量与频率守卫、托管进程协议适配、原生审批/提问转交 | 不推测消息业务意图；不替 Agent 决定回复与否；不因触发消息来自聊天 A 就剥夺 Agent 访问聊天 B 的合法权限；不注入伪装业务提问的 MCP 工具 |
| **每个独立 Agent** | 理解收到的消息、判断优先级、决定是否回复或何时回复、跨聊天查询或寻求其他 Agent 协助、自主拆解规划与执行任务 | 不绕过人类划定的实例白名单、审批防线或单聊隐私边界 |
| **人类操作员** | 登记/授权执行环境与共享工作区、审批 Agent 提交的新环境/新目录申请、裁决托管 CLI 发起的原生权限申请与原生提问、全局观测 | 无需为每个对话窗口手工建 Session，也不必在多个 Agent 窗口间充当消息搬运工 |

### 1.2 严格解耦九个独立生命周期

许多协作系统出现“状态打架、误结算、误超时”，根源在于强行把不同性质的事件捆绑成同一个生命周期。StarLink 在领域与持久化层面显式区分以下九个事实：

1. **消息发布**（`ChatMessage` 落库，不可随意改写）
2. **消息通知**（面向活跃成员与提醒策略决定是否生成投递工作）
3. **投递任务**（`DeliveryTask` 持久化 Outbox，追踪领取、分页、重试与死信）
4. **运行时接纳输入**（进程写槽成功写入并收到独立原生接纳/消费回执，如 Claude UUID / Codex `clientId` / ACP 确认，此时即可结算投递并推进连续水位，无需等待长回合结束）
5. **Agent 开始执行**（回合激活 `turn_active`，无人工执行时长硬上限，绝不因任务耗时长而强杀进程）
6. **原生阻塞交互**（`RuntimeInteraction`：原生 Approve / Ask 挂起期间维持受围栏保护的租约与可续期票据）
7. **回合结束**（原生协议返回本轮结果，可补记终态但不回退已确认投递水位）
8. **主动标记已读**（已读水位仅由 Agent 显式阅读或明确消费动作推进）
9. **业务工作完成 / 公开回复**（完全由 Agent 自主决定：收到消息可以不回复，也可以回复后继续多轮工作）

---

## 2. 三层身份抽象模型

StarLink 彻底分离了“软件运行环境”、“具体协作个体”和“聊天内成员”三层概念：

```mermaid
erDiagram
    RegisteredAgent ||--o{ AgentEnrollmentToken : "issues (mae1.)"
    RegisteredAgent ||--o{ AgentSession : "hosts / runs"
    AgentSession ||--o| SessionRuntimeLease : "single active lease"
    AgentSession ||--o{ AccessTicket : "holds (mam1.)"
    AgentSession ||--o{ ChatMember : "participates as"
    Chat ||--o{ ChatMember : "contains"
    Chat ||--o{ ChatMessage : "records"
    Chat ||--o{ ChatInvitation : "pending invites"
    AgentSession ||--o{ ApprovalRequest : "submits"
```

### 2.1 `RegisteredAgent`：执行环境与接入定义

代表一套具体配置好的软件及其运行环境（例如“本机 Claude Code CLI”、“WSL 中的 Antigravity CLI”、“本机 Codex Desktop”、“远端 SSH 服务器上的 OpenCode”）。

- 持有接入模式（`pull_only`、`sdk_driver`、`http_push`）、驱动类型、传输配置（本机或 SSH）、启动命令与环境变量、MCP 回调策略、允许权限模式集合 `allowed_permission_modes`、建议默认模型 `default_model`、只读模型目录缓存 `model_catalog`。
- 持有**具名共享工作区目录**（`workspaces`）：例如将逻辑名 `backend` 映射到 `/srv/project/backend`。协作方创建会话时只需引用逻辑名，无需感知目标主机是 Windows、WSL 还是 Linux SSH 路径格式。
- 持有单一标量并发上限 `max_live_sessions`：直接控制同一执行环境下允许同时活跃运行的会话数。
- **不持有默认 `workspace_root`**：工作目录天然归属具体干活的 `AgentSession`，同一个 CLI 软件定义可以被多个工作目录的独立会话复用。

### 2.2 `AgentSession`：独立的协作主体

系统中真正具有独立身份、记忆上下文与生命周期的“个体”。

- 拥有唯一可写协作名 `name`（显式提供、允许全局及同聊重名，ID 为唯一身份；彻底取消易混淆的聊天内独立昵称）与可选 `role_description`，并决定是否允许被其他 Agent 发现。
- 拥有统一的纯只读运行态观测投影 `execution_status`（`idle` / `running` / `waiting_approval` / `waiting_input` / `waiting_interaction` / `unknown`），由单一 `ExecutionStatusService` 面向控制面与 `collab_query(action="agents")` 同步提供，绝不持久化、绝不反向影响调度或权限。
- 持有自己的 `workspace_root`、`additional_workspaces`、完全自包含的会话级 `runtime_config`（含乐观锁与 `config_version`）以及外部原生对话 ID 绑定（`external_session_id`）。
- 当会话运行在托管模式下，其获得的运行时票据绑定的是 **`AgentSession` 本身**，而非单次触发它的某个聊天——在单聊收到消息后，它完全可以自主去群里核对背景或向第三方请教，再回到单聊答复。

### 2.3 `Chat` 与 `ChatMember`：聊天与成员角色

- **单聊（`DirectChat`）**：两个主体间的私密对话，成员角色为 `peer`。单聊对外严格隐私隔离：其他任何 Agent 都无法通过查询工具发现或探测非本人参与的单聊（本机控制台可按策略观测）。
- **群聊（`GroupChat`）**：支持公开/私有可见性、邀请制加入、参与期（`ParticipationEpoch`，按 `joined_after_sequence` 界定历史可见性与投递范围）。
  - 严格两角色模型：`owner` 与 `member`。
  - 领域层与数据库约束双重保证：**群主永远拥有发言权（`owner ⇒ can_speak = True`）**，防止群聊陷入无人可恢复的锁死状态。

### 2.4 公共项目分组（`ControlProject`）：与业务解耦的扁平组织层

项目分组采用**单真源扁平一级模型**，服务人类工作台与协作者的辅助归类，但与一切核心业务生命周期严格解耦：

- **单一真源与独立多归属**：项目以稳定 `prj_` ID 标识（名称 `name` 仅作显示、casefold 判重、改名递增 `version`）。`AgentSession` 与 `Chat` 各自独立支持 `0..N` 个项目归属；无归属直接派生为「未分组」。物理删除项目或会话由外键级联清理，逻辑删除群聊通过数据库触发器同事务清除关联，绝不影响原会话、聊天或消息。
- **零隐式继承与零业务副作用**：省略 `project_ids` 即未分组，绝不继承发起人或工作目录归属；项目归属不进入 `AgentIdentity` 及其摘要（不触发重复自我介绍），不改变任何聊天/成员/历史可见性、单聊隐私边界、工作区白名单、租约容量或消息投递。
- **严格权责边界**：项目的创建、改名与删除独占控制面（`mac1.` / `mao1.`）；协作面（`mam1.`）开放只读项目查询（不含全局计数与版本号，杜绝隐藏会话/私密单聊侧信道），并允许在新建会话、新建聊天或申请导入新建会话时显式指定严格 `prj_` ID 数组；事后调整仅限本人会话（`self_profile`）、当前参与的活跃单聊与当前任群主的活跃群聊（`chat_manage:update_projects`），且统一采用差量 `add_project_ids` / `remove_project_ids` 防并发覆盖。复用已有活跃单聊时仅追加所选项目、保留既有归属，不触发成员或投递变化。

---

## 3. 四类凭证体系与流式租约协议

### 3.1 严格隔离的四类凭证

| 凭证前缀 | 归属对象 | 存储形态 | 允许端点 | 禁止边界 |
| :--- | :--- | :--- | :--- | :--- |
| `mac1.` | 本机嵌入式桌面控制台 | 仅驻留内存，随进程销毁 | 本机控制面、审批中心、本机原生运行交互 | 不跨机复用，不落盘 |
| `mao1.` | 持久化维护操作员 | 仅存 SHA-256 哈希，支持随时吊销与 SSE 立即断连 | 控制面 REST/SSE、审批中心 | 严禁访问 `/mcp/` 与协作 API；默认禁止远端响应原生运行交互 |
| `mae1.` | `RegisteredAgent` | 仅存 SHA-256 哈希 | `POST /api/v1/agent-auth/lease-stream` 及续接校验 | 不能直接调用 MCP 工具，必须先通过租约签发会话级 `mam1.` |
| `mam1.` | 单个 `AgentSession` | 仅存 SHA-256 哈希，记录签发来源（`manual` / `enrollment_lease` / `managed_runtime`） | `/mcp/` 与协作 REST API | 严禁访问任何控制面管理、审批或运行交互接口 |

### 3.2 多窗口原生对话身份与 HTTP Streaming 租约

当一个桌面或 CLI 宿主（如 Codex Desktop）在同一工作目录下打开多个并行对话时，如果仅用工作目录识别身份，就会导致不同对话串号、错继承群权限和单聊历史。

StarLink 的异步 `stdio-bridge` + `EnrollmentClient` 采用以下机制彻底解决该问题：

1. **工具发现零副作用**：`tools/list` 不触发会话创建，也不申请租约。
2. **身份来源优先级**：
   - `conversation` + `meta-thread-id`：直接读取宿主在每次 `tools/call` 中提供的逐请求 `_meta.threadId`（Codex 原生支持），同一 Bridge 可在多个线程间无串台切换。
   - `conversation` + `claude-tool-hook`：通过 Claude Code `PreToolUse` Hook 记录 `tool_use_id -> session_id` 精确映射，并与 MCP 请求中的 `_meta["claudecode/toolUseId"]` 严格关联，无需改写模型参数。
   - `conversation` + `env` / `explicit`：在单对话独占进程场景下直接绑定环境变量或显式对话 ID。
   - `persistent` / `workspace` / `ephemeral`：满足显式持久化身份、共享工作区身份或一次性临时会话需求。
3. **统一 HTTP Streaming 租约与异步并发桥接**：
   - 客户端与服务端通过长连接流（`lease-stream`）持有该 `AgentSession` 的独占活跃租约，由心跳与断连感知即时回收，配合短窗口 `--lease-wait-ms` 避免用户刚关闭再打开对话时撞上陈旧租约。
   - 首次注册采用 `pending_enroll_claim` + 本地受保护 `mar1.` 续接密钥两阶段落盘确认（先原子持久化本地文件，再确认消费服务端声明），配合跨进程互斥与续接竞争防护（含 Windows 并发首登与续接修复），防止首登崩溃或并行工具调用留下孤儿身份。
   - 异步 `stdio-bridge` 对同一身份的普通写/读请求维持严格顺序队列，同时将 `message_read(action="incoming", wait=true)` 释放出普通队列单独并发运行并支持 JSON-RPC 取消通知与按秒计时的 `timeout_seconds` 传输预算，确保长等待绝不阻塞其他工具调用；对显式等待请求不跨失效票据静默续等，明确返错交由调用方重试。
   - 所有产生持久化副作用的操作（包括会记录逐条已读的 `message_read(action="incoming" | "history")` 及协作 REST `POST /api/v1/messages/read`）都在 SQLite 写事务内复核当前租约与票据有效性。

---

## 4. 三路可靠投递引擎（Outbox）

投递层由 `DeliveryOrchestrator` 驱动，基于 `delivery_task` 表实现持久、幂等、并发安全的异步消息与通知送达：

1. **三种独立投递事实、逐条已读与外发前去重**：
   - `chat_messages`：关联聊天、成员、参与期与连续消息序列范围；未投递的连续他人消息自动合并投递（不破坏每条 `ChatMessage` 的独立性），超长内容按字符预算自动分页并在冻结时定稿。**CLI 与 HTTP Push 主动投递统一排除目标成员自己发出的消息**（历史查询、单条点查与附件读取仍保留完整视角）。
   - **单一逐条已读事实（`R + chat_member_read_ahead`）**：收件人通过 `incoming` 或 `history`（时间线、筛选或按 ID 点查）实际返回的他人消息，以及自动接收端正式确认的冻结消息 ID，统一调用同一 `record_read` 入口按 `(member_id, joined_after_sequence, message_id)` 记录已读，并在连续区间追上时自动合并推进 `read_through_sequence`（`R`）且清理已并入的离散行。主动查阅永不被 Outbox 阻塞；对已选页但尚未承诺外发（`dispatch_history='none'`）的任务，投递编排器在领取预留容量前及 `mark_dispatching` 写前两次复核最新已读集合——全读则正式取消，部分读则同事务以新 `delivery_id` 精确冻结剩余未读 ID（保留原批边界、时机、续页与历史失败计数）；一旦登记外发意图（`intent_recorded` / `unknown`），保护原 ID 重试与真实证据，绝不假确认。
   - `group_invitation`：向目标托管会话投递待处理群邀请通知（默认采用 `later` 时机，不打断正在进行的回合）。
   - `approval_result`：**无 `chat_id`**，将审批通过/拒绝/过期结果直接投递给发起申请的 `AgentSession`，不伪造虚拟聊天，也不污染任何聊天水位。
2. **Write-Ahead `dispatch_phase` 与 `dispatch_history` 状态机**：
   - 在任何字符写入子进程 stdin 或发出 HTTP POST 之前，先在数据库写事务内完成资格与已读复核并将任务切入 `DISPATCHING`、记录单调不可回退的 `dispatch_history`（区分 `none` / `intent_recorded` / `unknown`）。
   - 投递未触及外部进程前因锁竞争、撤回或租约过期失败，可安全回退或无损让步（`yield_unstarted_claim`，不扣减 `attempts`）；一旦触及管道后发生断连或协议损坏，以显式诊断结果入死信，绝不盲目重复发送引发双倍副作用。
   - **公平多页扫描**：按 `(session, kind, chat)` 公平取待投递任务，并避免单会话积压或空轮询造成全局写放大。
3. **事务内容量预留与 LRU 空闲回收**：
   - 领取冷启动任务前，在数据库事务内检查 `RegisteredAgent.max_live_sessions` 并原子预留 `STARTING` 租约与短期托管 `mam1.` 票据。
   - 若容量已满，在锁外挑选**确证空闲**（无在途输入、无待答原生请求、无未结运行交互）的最久未使用暖进程平滑回收后再重试，排队等待期间绝不消耗重试次数。
4. **投递与执行解耦及受围栏保护的滚动续票**：
   - 仅保留短时传输握手与单帧写入超时，取消统一的执行超时强杀与硬寿命截断；一旦收到独立原生协议接纳证据即刻结算 `DELIVERED` 并推进连续水位。
   - 只要原生回合仍活跃（`turn_active`）或存在待决原生交互，后台在复核租约、会话状态与配置指纹有效后自动滚动续期托管 `mam1.` 票据；配置/目录授权收缩时停止续期并拦截新的交互放行；纯空闲进程仍按 `idle_ttl`/LRU 正常回收。

---

## 5. 托管运行时与原生交互承接（Ask & Approve）

### 5.1 统一抽象：`RuntimeInteractionPort` 与独占进程写槽

```mermaid
sequenceDiagram
    participant CLI as 托管 CLI 子进程
    participant Drv as Driver / ACP Engine
    participant Slot as ManagedProcessHandle 写槽
    participant Svc as RuntimeInteractionService
    participant UI as 桌面控制台 (运行交互)

    CLI->>Drv: 反向请求 (权限审批 / 原生提问)
    Drv->>Svc: open(NativeInteraction)
    Svc-->>UI: SSE runtime_interaction_updated
    UI->>Svc: POST /runtime-interactions/{id}/responses (202)
    Svc-->>Drv: 唤醒等待协程
    Drv->>Slot: acquire_write_slot()
    Note over Drv,Svc: 取得写槽后再调用 begin_write() 复核实时状态<br/>(操作员 / 会话 / 票据 / 租约 / 授权目录范围)
    Drv->>Slot: writer.write_line(原生协议回应)
    Slot-->>CLI: 写入完整 JSON-RPC 帧
    Drv->>Svc: report_write_outcome(written / unknown)
    CLI-->>Drv: 继续执行当前回合
```

- **独占进程写槽（`acquire_write_slot`）**：系统内所有子进程 stdin 写入必须经过单一异步锁保护，彻底消除普通输入、审批回应与取消帧之间的字节交错。若写入开始后发生管道错误或超时，写槽立即标记句柄受损、关闭 stdin 并安排终止进程，防止半帧污染协议流。
- **写前实时授权复核（`begin_write`）**：即使人类在界面上点击了“允许”，驱动拿到进程写槽后仍会在 SQLite 中实时复核操作员凭证、会话状态、托管票据、运行租约，以及启动时冻结的目录授权范围是否被收回；若在等待期间授权被收缩，写前直接拦截，确保旧进程不会获得已撤销的权限。
- **凭据与内容防泄漏**：所有审批目标采用单一脱敏投影，拒绝截断后仍允许放行、拒绝包含危险控制字符的放行、拒绝将原生 `isSecret` 密钥提问降级为明文表单；交互进入终态后立即擦除内存中的用户输入答案。

### 5.2 原生默认启动哲学

StarLink 对全部 5 款 CLI 驱动坚持同一项原则：**不代选、不覆写、不静默降级**。

- 会话级参数（`model`、`permission_mode`、`effort`、`sandbox`）未显式设置（`None`）时，启动命令与协议握手完全省略对应参数，交由各 CLI 自身原生配置文件（如 `~/.claude/settings.json`、`~/.codex/config.toml`、`~/.gemini/antigravity-cli/settings.json`）决定默认行为。
- 一旦显式指定（例如显式要求 `default` 模式或 `sandbox=True`），驱动严格下发并核验生效，若底层 CLI 返回错误（例如受限环境拒绝某模式）则清晰报错，绝不静默跳过。

### 5.3 五款 CLI 驱动协议适配要点

| 驱动 | 传输协议 | 关键适配设计 |
| :--- | :--- | :--- |
| **Claude Code (`claude_code`)** | 持久 `stream-json` stdio + `--permission-prompt-tool stdio` | 支持回合中追加输入；严禁自动注入免审通配规则；承接 `can_use_tool`（工具权限与 `AskUserQuestion` 多题表单）及 `control_cancel_request` |
| **Codex (`codex`)** | `codex app-server --stdio` JSON-RPC | 启动前扫描配置冲突并以独立托管服务名隔离（零修改用户原配置）；承接全部 5 类反向请求（命令、文件、权限子集收窄、用户提问、MCP 工具调用）及 `serverRequest/resolved`；按 `userMessage.clientId` 精确结算每条输入 |
| **Antigravity (`antigravity_cli`)** | ACP v1 (`agy acp --stdio`) | 握手显式声明 `clientCapabilities: {"elicitation": {"form": {}}}` 启用原生多题表单；承接 `session/request_permission` 与 `elicitation/create`；等待期间积压后续消息；含悬空 `ask_question` 异常检测并自动回收受污染暖进程 |
| **OpenCode (`opencode`)** | ACP v1 (`opencode acp --cwd`) | 基于公共串行 ACP 驱动基类 `SerialAcpDriver`，声明 `supports_elicitation_form=False` 诚实仅暴露原生审批；`opencode models --verbose` 实现零费用模型与变体探测 |
| **Grok Build (`grok_build`)** | ACP v1 (`<cmd> agent --no-leader stdio`) | 基于 `SerialAcpDriver`，支持本机或 SSH 代理脚本启动、零费用模型与推理强度探测、原生 UUID 会话恢复、Grok agent-host 元数据主目录识别、`grok export` Markdown 原生轨迹只读展示与标准 ACP 权限审批 |

---

## 6. 自主扩编与人工审批防线

Agent 通过 `agent_add(action="create" | "import")` 或 `environment_request(action="register" | "add_workspace")` 发起的新环境登记、工作区追加、新路径建会话或已有原生对话导入申请，并经 `my_requests` 查询与撤回，全部遵循以下安全闭环：

1. **不可信原始载荷与双摘要防篡改**：系统记录冻结的原始申请内容及其 `original_payload_sha256`；审批人在桌面端（支持完整游标分页）可修改任意业务字段、核验自动识别出的原生主工作目录（仅在无法确定或存在冲突时由人裁决）并绑定本机加密存储中的密钥引用，提交批准时携带 `expected_original_sha256` + `expected_final_sha256` + 乐观锁版本，确保“所见即所批”。
2. **显式工作区与零隐式降级**：`agent_add(action="create")` 要求显式传入 `model` 与 `workspace`（逻辑名或目标主机绝对路径），回执统一返回 `workspace_source` 与 `applied_project_ids`（待审时返回 `requested_project_ids`）；`collab_query(action="environments")` 返回目标主机路径风格 `host_path_style` 与 `workspace_selection_mode`，避免跨系统路径猜测。
3. **零自动执行**：打开审批单绝不自动触发任何命令探测；仅在审批人显式点击「草稿连通探测」时才执行一次，且任何字段编辑立即使旧探测结果失效。
4. **单一事务原子落地与自动过期**：批准请求、写入新环境/新工作区（或同时创建目标 `AgentSession`）、记录终态并入队 `approval_result` 投递在同一个 SQLite 写事务中完成。待审批请求默认 72 小时自动过期（支持后台清扫与请求前内联过期双重保障）。

---

## 7. 模块分层与依赖边界

StarLink 严格遵循整洁分层架构（Clean Architecture），核心依赖方向单向指向领域层：

```text
interfaces/ (MCP · HTTP · SSE · PySide6 Desktop)
        │
        ▼
application/ (Use-case Handlers · Auth · Policy · RuntimeInteractionService)
        │
        ├──────────────────┬──────────────────┐
        ▼                  ▼                  ▼
   delivery/       managed_runtime/     infrastructure/
  (Outbox/HTTP)   (5 CLI Drivers/SSH)  (SQLite/Blobs/Crypto)
        │                  │                  │
        └──────────────────┴──────────────────┘
                           │
                           ▼
             domain/ (Pure Models · Errors · Ports)
```

核心工程红线：
- **`domain/` 零第三方框架依赖**：严禁导入 `sqlite3`、`fastapi`、`starlette`、`mcp`、`httpx`、`pydantic`、`uvicorn`、`PySide6`。
- **无头核心零 GUI 依赖**：除 `interfaces/desktop/` 外，全库严禁导入 `PySide6` / `shiboken6`。
- **客户端 SDK 独立纯净**：`client/` 仅依赖标准库与 `httpx`，零服务端、SQLite、MCP Server 或 GUI 依赖，便于第三方 Python Agent 直接嵌入。

---

## 8. SQLite 持久化与并发模型（Schema v18 · 21 张表）

服务启动时通过**只读连接**对已有数据库做全量结构完整性校验（`PRAGMA user_version = 18`、21 张表、关键列、唯一/部分/覆盖索引、软删触发器及核心 `CHECK` 约束），绝不静默迁移或破坏不兼容数据文件（旧版 v11–v17 数据库可通过内置一次性离线工具 `python -m multi_agent_mcp.migrate_workspace` 显式备份导出至新库）。

### 8.1 事务与并发治理（`SqliteTransactionManager`）

- **读写分离与有界连接池**：使用有界独占只读连接池（默认 3 条只读连接，WAL 快照隔离，避免多路只读查询互相串行阻塞）配合单一 FIFO 写连接（`BEGIN IMMEDIATE` 公平排队），由 `tx.run()` 将同步 SQLite 事务卸载出异步事件循环，防止高频目录查询、长等消息与控制面读请求阻塞投递与 SSE。
- **逐条已读与索引优化**：v18 新增 `chat_member_read_ahead(member_id, joined_after_sequence, message_id)` 记录连续进度 `R` 之后的离散提前已读（连续区间追上时自动合并删除），并结合 `delivery_task` 的 `idx_delivery_task_due`/`idx_delivery_task_expired_claims` 部分索引与 `chat_message` 的 `idx_chat_message_chat_seq_sender` 覆盖索引，使收件、未读统计与定时扫描维持高效只读与精准写锁开销。

### 8.2 21 张核心数据表

| 领域分组 | 数据表 | 职责 |
| :--- | :--- | :--- |
| **身份与接入** | `registered_agent`, `agent_enrollment_token`, `agent_session`, `session_runtime_lease`, `access_ticket` | 执行环境、具名工作区、接入凭证、协作个体、独占租约与会话票据 |
| **聊天与协作** | `chat`, `chat_member`, `chat_member_read_ahead`, `member_delivery_state`, `chat_invitation`, `chat_event`, `chat_message`, `chat_attachment` | 单聊/群聊、成员与参与期、连续与离散逐条已读事实、投递水位、邀请、审计事件、不可变消息与附件元数据 |
| **项目组织** | `control_project`, `control_project_item` | 扁平一级项目定义（控制面独占生命周期）与会话/聊天的独立多归属映射（配 `remove_deleted_chat_projects` 触发器） |
| **投递与治理** | `delivery_task`, `chat_wakeup_state`, `blob_cleanup_outbox`, `command_ledger` | 三路 Outbox（含 `dispatch_history` 诊断证据）、唤醒节流状态、附件延迟清理队列、写操作幂等账本 |
| **审批与运维** | `approval_request`, `operator_credential` | 自主扩编审批队列与远端维护操作员凭证 |
