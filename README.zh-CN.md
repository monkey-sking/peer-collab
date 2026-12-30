# peer-collab

**零外部依赖的 SQLite 多会话协同总线、`PreToolUse` 写前防撞车护栏与 4 层跨项目智能唤醒路由器，专为并行 AI 编程会话打造。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)

[English](README.md) | 简体中文

当你同时开 2–5 个 AI 编程窗口（Antigravity、Claude Code 或混开）改同一个仓库，或者同时推进客户端 + 后端 + 官网多个关联仓库时，最常见的问题是：**互相覆盖文件、`HEAD` 推进却浑然不觉、或者靠人工在窗口之间复制粘贴状态**。

`peer-collab` 不起任何 MCP Server、不跑后台守护进程、零第三方依赖（纯 Python 3.9+ stdlib + SQLite WAL）：

- **`PreToolUse` 写前协商拦截**：仅当同一 checkout 目录内有另一个 `RUNNING` 会话刚改过同一文件时暂停一次并给出对方 ID；对 `IDLE` 会话和独立 `git worktree` 绝不误拦。
- **被动零唤醒 SQLite 总线**：在下一轮对话时增量注入未读广播、`git commit` / `git push` / 部署动态、定向异步便签（支持 `--notify` macOS 原生通知）与外部 `HEAD` 漂移，零唤醒额度消耗。
- **4 层跨项目智能唤醒（`peer-collab wake`）**：彻底废除模型手写 `curl` 中继。自动识别同项目直调 `send_message`、运行中目标退化为秒级 `bus_note`、拦截已归档旧会话、60s 冷却防风暴；仅在确需唤醒跨项目 `IDLE` 会话时创建非置顶 `flash` 一次性中继，携带双哨兵（100% 免疫 AMH 记忆污染与 `peers` 幽灵残留）及真实源地址信封，投递核验后 `try...finally` 立即 `DeleteConversation` 阅后即焚（超时自动落盘 `bus_note` 绝不丢信）。
- **跨 Harness 同库互通**：Claude Code 与 Antigravity 读写同一份 `bus.sqlite`，混开两个工具也能互相防撞车。
- **6 标签防循环协议**：`[FYI|NO_REPLY]`、`[DONE|NO_REPLY]`、`[ACK|NO_REPLY]`、`[ASK]`、`[NEGOTIATE]`、`[HANDOFF]`，杜绝 Agent 之间互相客套死循环。
- **跨仓 Project Group**：在 `groups.json` 里把关联仓库（如 `ios-app` + `api-worker` + `web-site`）绑定成一组，后端一部署客户端窗口下一轮自动看到。
- **与 AI Memory Hub (AMH) 无痛融合**：默认独立落在 `~/.peer-collab/`；若本机已安装 AMH（存在 `~/.ai-memory/peer-bus/`），则自动复用同一份 Schema v2 `bus.sqlite`，AMH Dashboard 零改动直读实时协同流。

---

## 快速开始

### 1. 安装 CLI

```bash
git clone https://github.com/monkey-sking/peer-collab.git
cd peer-collab
./scripts/install.sh
peer-collab doctor
```

### 2. 启用 Antigravity 插件

```bash
./scripts/install.sh --antigravity
# 可选：同时保留 ~/.local/bin/peer-bus 兼容软链
./scripts/install.sh --antigravity --link-legacy-peer-bus
```

如需中文拦截提示与内联状态条，可在环境中设置 `PEER_COLLAB_LANG=zh`。

### 3. 启用 Claude Code 适配器

自动备份并合并 hooks 到 `~/.claude/settings.json`：

```bash
./scripts/install.sh --merge-claude-settings
```

或先查看配置片段：`./scripts/install.sh --claude-code`（并把 [plugins/claude-code/CLAUDE.md.snippet](plugins/claude-code/CLAUDE.md.snippet) 追加到你的 `CLAUDE.md`）。

### 4. 配置跨仓项目组与常用命令

```bash
# 绑定关联仓库
peer-collab groups --set my-app ios-app,api-worker,web-site

# 查看同组活跃会话（自动提示同项目 send_message 或跨项目 note/wake 路由）
peer-collab roster

# 零唤醒广播里程碑
peer-collab broadcast "[FYI|NO_REPLY] api-worker v2 已上线，新增 channel 字段" --files src/index.ts

# 给指定会话留定向便签（12h 留存，--notify 发送 macOS 通知，--unlock 解锁共享文件护栏）
peer-collab note --to 1111aaaa --notify "[FYI|NO_REPLY] 请在跑单测前拉取最新 schema"
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] 仅改 src/server.ts 第 120-160 行"

# 跨项目立即唤醒休眠（IDLE）的 Antigravity 会话（严禁手写 curl 中继！）
peer-collab wake --to 1111aaaa "[HANDOFF] 后端 schema 已合入，请立即跑客户端回归测试"
peer-collab wake --to 1111aaaa --dry-run --json

# 查看协同时间线与健康状态
peer-collab feed --limit 20
peer-collab doctor
```

---

## 4 层跨项目路由决策表

严禁模型手写 `ConversationService/CreateConversation` `curl` 脚本，统一遵循以下 4 层路由（`peer-collab wake` 内部亦自动执行前置短路）：

| 层级 | 触发条件 | 标准通道 | 额外会话开销 |
|---|---|---|:---:|
| **Tier 0 — 同项目直通** | 双方 Antigravity `projectId` 相同 | 原生 `send_message(Recipient="<cid>", Message="<TAG> ...")`（误调 `wake` 会自动短路提示 `same_project_direct`） | `0` |
| **Tier 1 — 目标运行中** | 跨项目，但目标处于 `RUN_STATE_RUNNING` | `peer-collab note --to <cid> "<TAG> ..."` — 目标数秒内下一 `PreInvocation` step 自动注入（`wake` 自动短路为 `fastpath_running_note`） | `0` |
| **Tier 2 — 常规异步协同（默认）** | 里程碑广播、只读调研回流、非阻塞留言、文件解锁 | `peer-collab note --to <cid> [--notify] [--unlock] "<TAG> ..."` 或 `broadcast` | `0` |
| **Tier 3 — 跨项目休眠立即唤醒** | 用户显式要求立即叫醒另一项目未归档的 `RUN_STATE_IDLE` 会话 | `peer-collab wake --to <cid> "<TAG> ..."` — 非置顶 `flash` 一次性中继 + 双哨兵零污染 + 源地址防黑洞信封 + 60s 冷却 + 核验后 `DeleteConversation` 阅后即焚（超时自动降级 `bus_note`） | `0` 残留（~2s 自动物理删除） |

---

## 与 AMH 无痛融合规则

总线目录按以下优先级解析（可通过 `peer-collab doctor` 的 `bus_dir_source` 核查）：

1. `PEER_BUS_DIR` 环境变量
2. `~/.peer-collab/config.json`（`{"bus_dir": "..."}`）
3. 自动检测 `~/.ai-memory/peer-bus/`（本机已装 AMH 时零配置直连）
4. 默认独立目录 `~/.peer-collab/`（绝不污染 `~/.ai-memory/`）

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT © 2026 RunKing / ProcesszeroTeam
