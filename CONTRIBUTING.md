# Contributing to StarLink

感谢你对 **StarLink** 的关注与贡献！为了保持项目的架构清晰度与高可靠性，请在提交 Issue 或 Pull Request 之前了解以下工程规范与架构约束。

---

## 1. 开发环境准备

```bash
git clone https://github.com/Simple0-0/StarLink.git
cd StarLink

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -e ".[desktop,dev]"
```

---

## 2. 必须遵守的架构红线

StarLink 采用严格的分层架构，所有改动必须满足以下不变量：

1. **领域层零外部依赖（`src/multi_agent_mcp/domain/`）**
   - 严禁导入 `sqlite3`、`fastapi`、`starlette`、`mcp`、`httpx`、`pydantic`、`uvicorn`、`PySide6`、`shiboken6`。
   - 严禁反向导入 `application`、`delivery`、`managed_runtime`、`infrastructure`、`interfaces` 或 `bootstrap`。
2. **无头核心零 GUI 依赖**
   - 除 `src/multi_agent_mcp/interfaces/desktop/` 外，任何模块不得导入 `PySide6` 或 `shiboken6`。
3. **Client SDK 独立纯净（`src/multi_agent_mcp/client/`）**
   - 不得引入服务端框架、SQLite、MCP Server 或 GUI 依赖。
4. **保持中继定位与精简工具面**
   - MCP 协作协议维持 **9 工具 / 32 种调用** 的平等协作边界；不新增伪装业务对话的“询问人类”工具。
   - 不替 Agent 做业务决策；托管 CLI 的未指定运行参数严格遵循各 CLI 的原生默认配置。
5. **独占进程写槽与写前实时复核**
   - 所有托管子进程的 stdin 写入必须通过 `ManagedProcessHandle.acquire_write_slot()` 完成，严禁引入无锁并发写。
6. **拒绝补丁式命名与隐式向后兼容垫片**
   - 禁止新建以 `legacy`、`helper`、`utils` 命名的杂物模块；重构时以清晰、单一权威实现替代旧路径。

---

## 3. 代码风格与静态检查

提交前请务必执行格式化与静态检查：

```bash
ruff format --check src
ruff check --select E,F,I,B,W --ignore E501 src
```

自动格式化命令：

```bash
ruff format src
ruff check --fix --select E,F,I,B,W --ignore E501 src
```

---

## 4. 扩展新 CLI 驱动或宿主适配器指引

如果你希望为 StarLink 增加新的托管 CLI 驱动（如基于 ACP 或专有 JSON-RPC 协议的 Agent）：

1. 在 `domain/model/agent.py` 中声明新的 `AgentDriverKind`、自包含的会话运行配置 dataclass（所有可选运行参数默认 `None`，遵循原生默认哲学）及合法权限模式集合。
2. 在 `managed_runtime/` 中实现 `AgentDriverPort`（如原生支持 ACP v1，可直接复用 `AcpStdioConnection`），明确声明真实能力矩阵（`supports_managed_execution`、`supports_model_listing`、`supports_mid_turn_input`、`interaction_kinds`），严禁虚报原生不支持的交互类型。
3. 接入 `RuntimeInteractionPort` 与独占进程写槽，严格区分单项拒绝、整轮取消与管道损坏恢复路径。
4. 在 `bootstrap/app_factory.py` 注册驱动，并在桌面端 `driver_options_widget.py` / `agent_dialog.py` 中补齐对应配置表单。

---

## 5. 提交流程

1. Fork 本仓库并从 `main` 拉取清晰命名的特性分支（例如 `feat/cursor-driver`、`fix/acp-cancel-race`）。
2. 保持每个 PR 聚焦单一主题，确保 `ruff format --check` 与 `ruff check` 全量通过。
3. 在 PR 描述中清楚说明：修改动机、涉及边界与验证方式（禁止在提交中包含本地 `.sqlite` 数据库、`.token` 凭证、个人路径或真实付费账号凭据）。
