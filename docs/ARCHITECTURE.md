# StarLink 系统架构与设计理念

本文档阐述 **StarLink**（0.4.0）的核心抽象思想、Rust 服务核与运行时分层、三层身份与凭证租约模型、可靠投递与逐条已读机制、原生交互承接架构，以及严格的单向依赖与安全边界。

---

## 1. 核心设计哲学

StarLink 的设计始于一个与传统多 Agent 框架截然不同的定位：

> **StarLink 是独立多 Agent 的通信与能力中继枢纽，而非接管决策的强编排器。**  
> **中继层可以因权限、边界或一致性规则拒绝或暂停一条消息，但绝不替任何 Agent 决定下一步做什么。**

### 1.1 职责划分

| 职责方 | 负责范围 | 严禁越界 |
| :--- | :--- | :--- |
| **StarLink 服务核心（`starlink-server` + `starlink-runtime`）** | 身份认证与租约、9 工具 32 调用目录、单聊/群聊与成员权限、消息与附件事实、逐条已读、三路可靠投递、容量与频率守卫、六款 CLI 协议适配、原生审批/提问转交 | 不推测消息业务意图；不替 Agent 决定回复与否；不因触发消息来自聊天 A 就剥夺 Agent 访问聊天 B 的合法权限；不注入伪装业务提问的 MCP 工具 |
| **每个独立 Agent** | 理解收到的消息、判断优先级、决定是否回复或何时回复、跨聊天查询或寻求其他 Agent 协助、自主拆解规划与执行任务 | 不绕过人类划定的实例白名单、审批防线或单聊隐私边界 |
| **人类操作员** | 登记/授权执行环境与共享工作区、审批 Agent 提交的新环境/新目录/导入申请、裁决托管 CLI 发起的原生权限申请与原生提问、全局观测与项目整理 | 无需为每个对话窗口手工建 Session，也不必在多个 Agent 窗口间充当消息搬运工 |

### 1.2 严格解耦九个独立生命周期

StarLink 在领域与持久化层面显式区分以下九个相互独立的事实，避免状态打架、误结算与误杀长任务：

1. **消息发布**（`ChatMessage` 落库，不可随意改写）
2. **消息通知**（面向活跃成员与提醒策略决定是否生成投递工作）
3. **投递任务**（`DeliveryTask` 持久化 Outbox，追踪领取、分页、重试与死信）
4. **运行时接纳输入**（经独占进程写槽写入并收到独立原生接纳证据——`claude_assistant` / `codex_user_message` / `acp_turn` / `native_result`——此时即可结算 `DELIVERED` 并推进连续水位，无需等待长回合结束）
5. **Agent 开始执行**（回合激活，不对业务工作时长施加人为硬截断）
6. **原生阻塞交互**（`RuntimeInteraction`：原生 Approve / Ask 挂起期间维持受围栏保护的租约与可续期票据）
7. **回合结束**（原生协议返回本轮结果，可补记 `ack_json.turn_outcome`，绝不撤销已确认的 `DELIVERED`）
8. **主动标记已读**（已读状态由 Agent 实际读取或自动投递确认推进，本人发言不计本人未读）
9. **业务工作完成 / 公开回复**（完全由 Agent 自主决定：原生回合结束不代表业务完成）

---

## 2. 三层身份抽象与公共项目层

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
    ControlProject ||--o{ ControlProjectItem : "labels independently"
```

### 2.1 `RegisteredAgent`（执行环境）、`AgentSession`（协作主体）与 `ChatMember`（聊天成员）

- **`RegisteredAgent`**：定义软件及其运行环境（启动命令、本机或 SSH 传输、共享具名工作区 `workspaces`、允许权限模式、`max_live_sessions` 标量并发上限、只读模型目录缓存），不持有默认 `workspace_root`。
- **`AgentSession`**：真正拥有独立上下文、唯一可写协作名 `name`（允许同名、ID 为唯一身份）、工作目录、自包含 `runtime_config` 与原生对话绑定（`external_session_id`）的协作个体；控制面与 `collab_query(action="agents")` 共享同一纯只读 `execution_status` 观测投影（绝不持久化、绝不反向驱动调度或权限）。
- **`Chat` 与 `ChatMember`**：单聊（`peer`）严格对外隐私隔离；群聊严格两角色（`owner` / `member`），领域与数据库约束双重保证 `owner ⇒ can_speak = true`。

### 2.2 公共项目分组（`ControlProject`）

- 扁平一级项目（`prj_`），`AgentSession` 与 `Chat` 各自独立支持 `0..N` 多归属，省略即未分组、零隐式继承、绝不影响权限、投递或原生上下文。
- 创建、改名、删除独占控制面；协作面开放只读查询（不含全局计数或版本防侧信道），并允许在建会话/建聊/新建导入时显式传 `project_ids`，事后仅允许调整本人会话、当前参与的活跃单聊（复用时仅追加）及当前任群主的活跃群聊。

---

## 3. 四类凭证体系、独立 Rust Bridge 与流式租约

### 3.1 严格隔离的四类凭证

| 凭证前缀 | 归属对象 | 存储形态 | 允许端点 | 禁止边界 |
| :--- | :--- | :--- | :--- | :--- |
| `mac1.` | 本机嵌入式桌面控制台 | 桌面生成后经受限管道注入本机 `starlink-server` 内存 | 本机控制面、审批中心、本机原生运行交互 | 不跨机复用，不落盘 |
| `mao1.` | 持久化维护操作员 | 仅存 SHA-256 哈希，支持随时吊销与 SSE 立即断连 | 控制面 REST/SSE、审批中心 | 严禁访问 `/mcp/` 与协作 API；默认禁止远端响应原生运行交互 |
| `mae1.` | `RegisteredAgent` | 仅存 SHA-256 哈希 | `POST /api/v1/agent-auth/lease-stream` 及续接校验 | 不能直接调用 MCP 工具，须经租约签发会话级 `mam1.` |
| `mam1.` | 单个 `AgentSession` | 仅存 SHA-256 哈希，区分 `manual` / `enrollment_lease` / `managed_runtime` | `/mcp/` 与协作 REST API | 严禁访问任何控制面管理、审批或运行交互接口 |

### 3.2 原生 `starlink-bridge` 与流式租约生命周期

外部宿主通过独立 Rust 客户端 `starlink-bridge`（拥有独立 `bridge/Cargo.lock`，无需 Python 解释器）接入服务端：

1. **工具发现零副作用**：`tools/list` 通过只读目录校验透传，不建会话、不占租约。
2. **明确身份来源**：支持 Codex `_meta.threadId`（`meta-thread-id`）、Claude Code 原生 `starlink-bridge claude-tool-hook` 关联、`env` / `explicit`，以及显式 `persistent` / `workspace` / `ephemeral` 模式，不静默猜测或降级。
3. **本地 v2 受保护续接与单活租约**：首次接入采用 `pending_enroll_claim` + 本地受保护 `mar1.`（Windows DPAPI / Unix `0600` + 同键文件锁）先持久化后确认；服务端对 `lease-stream` 在准入前预留有界终结名额，由独立租约持有者负责从签发直至条件原子释放及进程关停屏障排空，配合单调挑战序号（含双帧窗口与同帧精确重放）确保单活一致性。
4. **并发与等待解耦**：`starlink-bridge` 保持单身份普通请求有序，同时在进入 `message_read(incoming, wait=true)` 后释放普通顺序锁，支持精确 JSON-RPC 取消与背压，长等待绝不阻塞同身份其他调用。

---

## 4. 三路可靠投递引擎与逐条已读去重

`server/src/delivery/` 驱动基于 `delivery_task` 表的三路异步投递（`chat_messages`、`group_invitation`、`approval_result`）：

1. **逐条已读（`R + chat_member_read_ahead`）与外发前精确去重**：
   - 收件人通过 `incoming` 或 `history` 实际返回的他人消息，以及自动接收端正式确认的冻结消息 ID，统一记录逐条已读并在连续前缀追上时自动合并推进 `read_through_sequence`（`R`）。
   - 主动收件永不被 Outbox 阻塞；对尚未记录外发意图（`dispatch_history='none'`）的冻结页，在领取及外发写前再次核对未读集合——全读取消，部分读则同事务取消旧任务并以新 `delivery_id` 精确冻结剩余任意未读子集（保留原批边界、时机与续页）。
2. **Write-Ahead 外发屏障与四态分离**：
   - 严格区分跨尝试 `dispatch_history`（`none` / `intent_recorded` / `unknown`）、单次尝试 `dispatch_phase`（`not_started` / `dispatching` / `confirmed`）、确认后补记的回合终态 `turn_outcome` 以及死信状态。
   - CLI 写前失败可安全让步或重试；一旦触及进程 stdin 发生断连或管道损坏，标记句柄损毁、终止子进程并以 `DELIVERY_OUTCOME_UNKNOWN` 落死信，绝不盲目重投。`http_push` 依协议要求对端按 `delivery_id` 幂等去重，ACK 丢失时仍可按同 `delivery_id` 在预算内重试。
3. **运行模式隔离与容量治理**：
   - `serve --no-managed-runtime` 在候选查询与复核层跳过未启用驱动的 `sdk_driver` 任务（既不吞任务也不空转饿死 `http_push`），同时照常回收过期 `claimed` 任务。
   - 冷启动前在写事务内原子预留 `max_live_sessions` 名额与托管 `mam1.` 票据；容量满时在锁外按 LRU 平滑回收确证空闲进程，排队不扣减重试次数。

---

## 5. Rust 托管运行时与原生交互承接

### 5.1 独占进程写槽与写前实时复核

```mermaid
sequenceDiagram
    participant CLI as 托管 CLI 子进程
    participant Rt as starlink-runtime
    participant Slot as 独占进程写槽
    participant Svc as server/interactions
    participant UI as PySide6 桌面控制台

    CLI->>Rt: 反向请求 (权限审批 / 原生提问)
    Rt->>Svc: 注册 NativeInteraction
    Svc-->>UI: SSE runtime_interaction_updated
    UI->>Svc: POST /runtime-interactions/{id}/responses (202)
    Svc-->>Rt: 唤醒等待任务
    Rt->>Slot: 获取独占写槽
    Note over Rt,Svc: 取得写槽后再调用 begin_write 实时复核<br/>(操作员 / 会话 / 票据 / 租约 / 目录授权范围)
    Rt->>Slot: 写入完整原生协议帧
    Slot-->>CLI: 发送回应
    Rt->>Svc: finish_write(written / unknown)
    CLI-->>Rt: 继续当前回合
```

- **独占写槽与防半帧污染**：同一托管子进程的 stdin 写入严格串行；写入中途若超时、取消或 I/O 报错，立即封锁连接并终止进程，杜绝半帧残留在协议流中。
- **写前实时复核**：即使人类在 UI 上提交了允许，拿到写槽后仍实时在 SQLite 中复核操作员、会话、票据、租约与授权目录范围；授权被收缩时写前即拦截。
- **本机直连与 SSH 只读采集**：支持对本机已显式登记连接的在线 Codex（WebSocket JSON-RPC）与 OpenCode（HTTP）进程安全投递（严格核验空闲、工作目录与租约，不接管其原生审批）；SSH 远端仅通过 `runtime/src/collect/` 下固定的零依赖只读脚本在目标机采集证据，业务裁决统一收口在 Rust。

### 5.2 六款托管 CLI 驱动与原生默认哲学

未显式设置的会话运行参数（模型、权限模式、推理强度、沙箱）一律省略，严格交由各 CLI 自身原生配置决定：

| 驱动 | 协议与恢复方式 | 原生能力要点 |
| :--- | :--- | :--- |
| `claude_code` | 持久 `stream-json` stdio（`--resume`） | 轮中追加、原生权限审批与 `AskUserQuestion` 多题表单、流式目录与轨迹读取 |
| `codex` | `codex app-server --stdio` JSON-RPC（`thread/resume`） | 轮中追加、隔离托管 MCP 名、原生命令/文件/权限子集/MCP 审批与提问、支持本机显式连接 |
| `antigravity_cli` | ACP v1（`acp --stdio`，`session/load`） | 声明 ACP 表单能力承接多题 Ask 与 Approve、只读 SQLite 与锁目录识别 |
| `opencode` | ACP v1（`acp --cwd`，`session/load`） | 原生 Approve、零费用模型探测、支持本机显式连接 |
| `grok_build` | ACP v1（`agent --no-leader stdio`，`session/load`） | 原生 Approve、模型与推理强度探测、原生模式与只读轨迹导出 |
| `deepseek_harness` | ACP（`session/resume`，不降级 `load`） | 原生 Approve、模型探测；原生 ACP 不提供历史回放 |

---

## 6. Workspace 分层与单向依赖边界

StarLink 0.4.0 采用严格的单向依赖布局，彻底分离协议契约、托管运行时、服务端实现、独立桥接与桌面客户端：

```text
               ┌────────────────────────┐      ┌──────────────────────┐
               │  bridge/ (独立 Cargo)  │      │ python/multi_agent_mcp│
               │   starlink-bridge      │      │  Desktop Qt + SDK    │
               └───────────┬────────────┘      └──────────┬───────────┘
                           │ HTTP / MCP / SSE / 管道自举  │
                           ▼                              ▼
               ┌──────────────────────────────────────────────────────┐
               │              server/ (starlink-server)               │
               │  HTTP/MCP/SSE · SQLite v19 · Auth · Outbox · CLI     │
               └───────────────────┬──────────────────┬───────────────┘
                                   │                  │
                                   ▼                  ▼
                     ┌───────────────────┐  ┌─────────────────────────┐
                     │ runtime/          │  │ domain/                 │
                     │ starlink-runtime  ├─▶│ starlink-domain         │
                     │ (6 驱动/SSH/采集)  │  │ (纯协议/静态 JSON 声明) │
                     └───────────────────┘  └─────────────────────────┘
```

核心工程红线：
- **全域 `#![forbid(unsafe_code)]`**（Workspace 级 lint 约束）。
- **`domain/`（`starlink-domain`）**：纯领域模型、规范 JSON/SHA-256、工具与驱动静态声明（`domain/protocol/*.json`），零异步运行时、零 SQLite、零进程/网络 I/O。
- **`runtime/`（`starlink-runtime`）**：仅依赖 `starlink-domain` 端口契约，不反向依赖 `server/`；SSH 远端仅保留无业务裁决的只读采集脚本（`runtime/src/collect/`）。
- **`bridge/`（`starlink-bridge`）**：保留独立 `Cargo.lock` 与极简依赖，与服务端仅通过公开 HTTP / MCP / `lease-stream` 协议通信。
- **`python/multi_agent_mcp/`**：桌面 UI 仅通过 HTTP/SSE 与受限管道监管本地 `starlink-server`，其展示元数据 `display.json` 由 `tools/project_display.py` 从 `domain/protocol/*.json` 单向投影生成；`client/` SDK 仅依赖 `httpx` 与标准库，零 GUI/服务端依赖。

---

## 7. SQLite 持久化与并发模型（Schema v19 · 21 张表）

- **只读前置完整性校验与排他锁**：启动时先获取 `<db_path>.server.lock` 单实例 OS 排他锁（Windows `LockFileEx` 锁偏移 0 长度 1，Unix `flock`），随后以严格只读连接比对 `PRAGMA user_version = 19` 与 `server/protocol/schema.sql` 定义的全部 21 张表、索引与触发器（`remove_deleted_chat_projects`），不匹配即零字节修改直接拒绝。
- **有界只读连接池 + 单一 FIFO 写者**：数据库事务在独立阻塞线程中执行，绝不跨异步 `.await` 持有连接；支持排队取消与提交期取消护盾，高并发长等待与目录查询不阻塞写事务与租约释放。

| 领域分组 | 21 张核心数据表 | 职责 |
| :--- | :--- | :--- |
| **身份与接入** | `registered_agent`, `agent_enrollment_token`, `agent_session`, `session_runtime_lease`, `access_ticket` | 执行环境、具名工作区、接入凭证、协作个体、独占租约与会话票据 |
| **聊天与协作** | `chat`, `chat_member`, `chat_member_read_ahead`, `member_delivery_state`, `chat_invitation`, `chat_event`, `chat_message`, `chat_attachment` | 单聊/群聊、成员与参与期、连续与离散逐条已读事实、投递水位、邀请、审计事件、不可变消息与附件元数据 |
| **项目组织** | `control_project`, `control_project_item` | 扁平一级项目定义与会话/聊天的独立多归属映射（配软删触发器） |
| **投递与治理** | `delivery_task`, `chat_wakeup_state`, `blob_cleanup_outbox`, `command_ledger` | 三路 Outbox（含 `dispatch_history` 与冻结页）、唤醒节流、附件延迟清理队列、写操作幂等账本 |
| **审批与运维** | `approval_request`, `operator_credential` | 自主扩编审批队列与远端维护操作员凭证 |
