# peer-collab

**零外部依赖的 SQLite 多会话协同总线与 `PreToolUse` 写前防撞车护栏，专为并行 AI 编程会话打造。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)

[English](README.md) | 简体中文

当你同时开 2–5 个 AI 编程窗口（Antigravity、Claude Code 或混开）改同一个仓库，或者同时推进客户端 + 后端 + 官网多个关联仓库时，最常见的问题是：**互相覆盖文件、`HEAD` 推进却浑然不觉、或者靠人工在窗口之间复制粘贴状态**。

`peer-collab` 不起任何 MCP Server、不跑后台守护进程、零第三方依赖（纯 Python 3.9+ stdlib + SQLite WAL）：

- **`PreToolUse` 写前协商拦截**：仅当同一 checkout 目录内有另一个 `RUNNING` 会话刚改过同一文件时暂停一次并给出对方 ID；对 `IDLE` 会话和独立 `git worktree` 绝不误拦。
- **被动零唤醒 SQLite 总线**：在下一轮对话时增量注入未读广播、`git commit` / `git push` / 部署动态、定向异步便签与外部 `HEAD` 漂移，零唤醒额度消耗。
- **跨 Harness 同库互通**：Claude Code 与 Antigravity 读写同一份 `bus.sqlite`，混开两个工具也能互相防撞车。
- **6 标签防循环协议**：`[FYI|NO_REPLY]`、`[DONE|NO_REPLY]`、`[ACK|NO_REPLY]`、`[ASK]`、`[NEGOTIATE]`、`[HANDOFF]`，杜绝 Agent 之间互相客套死循环。
- **跨仓 Project Group**：在 `groups.json` 里把关联仓库（如 `ios-app` + `api-worker` + `web-site`）绑定成一组，后端一部署客户端窗口下一轮自动看到。
- **极低 Token 噪音**：惰性 `peer_join`（只读问答零噪音）、分层 TTL（群广播 2h vs 定向便签 12h）、连续提交/推送自动折叠（`(+N earlier)`）、子代理杂音过滤与自动清理。
- **与 AI Memory Hub (AMH) 无痛融合**：默认独立落在 `~/.peer-collab/`，不依赖 AMH；若本机已安装 AMH（存在 `~/.ai-memory/peer-bus/`），则自动复用同一份 Schema v2 `bus.sqlite`，AMH Dashboard 零改动直读实时协同流。

---

## 快速开始

### 1. 安装 CLI

```bash
git clone https://github.com/ProcesszeroTeam/peer-collab.git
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

# 查看同组活跃会话
peer-collab roster

# 零唤醒广播里程碑
peer-collab broadcast "[FYI|NO_REPLY] api-worker v2 已上线，新增 channel 字段" --files src/index.ts

# 给指定会话留定向便签（12h 留存，--unlock 同时解锁共享文件护栏）
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] 仅改 src/server.ts 第 120-160 行"

# 查看协同时间线与健康状态
peer-collab feed --limit 20
peer-collab doctor
```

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
