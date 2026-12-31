# Contributing to StarLink

感谢你对 **StarLink** 的关注与贡献！为了保持项目的架构清晰度与高可靠性，请在提交 Issue 或 Pull Request 之前了解以下工程规范与架构约束。

---

## 1. 开发环境准备

构建完整源码需要 **Rust 1.101+（edition 2024）**、平台 C 编译器/链接器与 **Python 3.11+**。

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

也可以单独构建 Rust Workspace 与独立 Bridge：

```bash
cargo build --locked --release
cargo build --locked --release --manifest-path bridge/Cargo.toml
```

---

## 2. 必须遵守的架构红线

StarLink 采用严格的单向分层架构，所有改动必须满足以下不变量：

1. **Workspace 级内存安全与单向依赖**
   - Rust Workspace 启用 `unsafe_code = "forbid"`。
   - `domain/`（`starlink-domain`）仅包含纯协议、规范序列化与静态声明（`domain/protocol/*.json`），严禁引入数据库、HTTP 框架、进程或网络 I/O 依赖。
   - `runtime/`（`starlink-runtime`）仅依赖 `starlink-domain` 端口，严禁反向依赖 `server/`。
   - `bridge/`（`starlink-bridge`）保持独立 `Cargo.lock` 与极简客户端职责，不耦合服务端实现。
2. **Python 桌面端与 SDK 边界清晰**
   - 桌面端（`python/multi_agent_mcp/interfaces/desktop/`）仅通过 HTTP/SSE 与受限子进程管道同 `starlink-server` 通信，严禁直接读写业务 SQLite 或复制服务端业务策略。
   - 桌面只读展示投影 `python/multi_agent_mcp/interfaces/desktop/display.json` 由 `tools/project_display.py` 从 `domain/protocol/*.json` 单向生成，改动驱动或环境静态声明后必须重新生成并通过校验。
   - Client SDK（`python/multi_agent_mcp/client/`）仅依赖标准库与 `httpx`，严禁引入 GUI 或服务端框架依赖。
3. **保持中继定位与精简工具面**
   - MCP 协作协议维持 **9 工具 / 32 种调用** 的平等协作边界；不新增伪装业务对话的“询问人类”工具。
   - 不替 Agent 做业务决策；托管 CLI 的未指定运行参数严格遵循各 CLI 的原生默认配置。
4. **独占进程写槽、写前复核与单实例锁**
   - 所有托管子进程的 stdin 写入必须经过独占写槽，部分写入或管道损坏必须封锁连接并终止进程，绝不复用脏流。
   - 离线维护命令（`starlink-server init-admin` / `issue-ticket` / `reset-resume-secret`）必须获取同一单实例 OS 排他锁，禁止在服务在线时旁路写库。
5. **拒绝补丁式命名与隐式向后兼容垫片**
   - 禁止新建以 `legacy`、`helper`、`utils` 命名的杂物模块；重构时以清晰、单一权威实现替代旧路径，不引入静默自动升级或双后端并行。

---

## 3. 代码风格与静态检查

提交前请运行 Rust、Python 与协议投影检查：

```bash
# Rust 格式化、Clippy 与测试（Workspace + 独立 Bridge）
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets --all-features -- -D warnings -D clippy::await_holding_lock -D clippy::large_futures
cargo test --locked --workspace

cargo fmt --manifest-path bridge/Cargo.toml --all --check
cargo clippy --manifest-path bridge/Cargo.toml --locked --all-targets -- -D warnings
cargo test --manifest-path bridge/Cargo.toml --locked

# 校验桌面展示投影与 domain/protocol 一致
python tools/project_display.py --check

# Python 代码格式与静态检查
ruff format --check python tools
ruff check --select E,F,I,B,W --ignore E501 python tools
```

---

## 4. 扩展新 CLI 驱动指引

如果你希望为 StarLink 增加新的托管 CLI 驱动：

1. 在 `domain/protocol/drivers.json` 与 `domain/src/environment.rs` 中声明新驱动类型、保留参数列表、合法权限模式与默认配置（可选参数默认 `None`，遵循原生默认哲学），并运行 `python tools/project_display.py` 更新桌面展示投影。
2. 在 `runtime/src/` 中按 `runtime/src/ports.rs` 契约实现驱动（ACP 驱动可复用 `runtime/src/session/acp.rs`），诚实声明真实能力矩阵与原生交互族，并在 `runtime/src/collect/` 中仅保留无业务裁决的 SSH 只读采集逻辑。
3. 在 `server/src/managed.rs` 注册驱动，并在桌面端 `python/multi_agent_mcp/interfaces/desktop/dialogs/` 补齐必要的配置项展示。

---

## 5. 提交流程

1. Fork 本仓库并从 `main` 拉取清晰命名的特性分支（例如 `feat/new-driver`、`fix/acp-cancel-race`）。
2. 保持每个 PR 聚焦单一主题，确保上述 Rust、投影与 Python 静态检查全部通过。
3. 在 PR 描述中说明修改动机、影响边界与验证方式（严禁提交本地 `.sqlite` 数据库、`.token` 凭证、构建产物 `target/`、个人路径或真实账号凭据）。
