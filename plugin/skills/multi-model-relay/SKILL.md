---
name: multi-model-relay
description: 使用与管理 mcp-cli-relay 多模型 CLI 桥接插件：打开原生交互式「多模型控制台」、校准各引擎余量、补记外部会话消耗、排查健康状态以及通过 bridge.config.json 替换为 Claude Code / Codex / Gemini CLI 等自定义命令行工具。
---

# mcp-cli-relay 使用指南

## 1. 打开原生交互式「多模型控制台」

* 用户需要查看余额、跨会话消耗流水、调整 `relay_chain` 顺位或做健康体检时，直接调用 `open_relay_dashboard`（也可提醒用户点击右侧栏 `+` 号或左侧栏「多模型控制台」）。
* 面板内的按钮全部走 `app-only` 通道，**不消耗主大脑模型 Token**。

## 2. 额度校准与跨会话补记

* **自动统计范围**：所有通过 MCP 发起的会话（含多个窗口、多个工作区以及超时/降级前失败的尝试）都会自动记录到 `~/.local-cli-bridge/stats.jsonl` 并跨进程加锁对账进 `~/.local-cli-bridge/quotas.json`。
* **校准实盘余量**：使用控制台行内「校准余量」表单，或调用 `manage_quota_budget(action="set", engine="<pool>", remaining=<数值>)`。
* **补记外部桌面端/终端会话**：对于未走 MCP 的纯桌面端手动对话，可通过控制台「补记外部消耗」或 `manage_quota_budget(action="deduct", engine="<pool>", amount=<数值>, note="...")` 入账。

## 3. 零改代码替换其他 CLI

在 `<workspace>/bridge.config.json` 或 `~/.local-cli-bridge/bridge.config.json` 中声明 `scan_engine`、`relay_chain` 与 `custom_engines`，即可将默认引擎无缝替换为 `claude`、`codex`、`gemini`、`aider`、`opencode` 等任意支持 stdin 非交互执行的 CLI 工具。

## 4. 常见排障

* 运行 `check_bridge_health(deep=True)` 或控制台「CLI 体检」核验可执行文件路径、登录状态和可用模型。
* 若接力链触发 `dirty_workspace_abort` 熔断，先检查 `git status` 确认半成品改动，再决定回滚或显式传 `allow_dirty_fallback=True` 续跑。
