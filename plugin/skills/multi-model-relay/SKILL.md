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

## 4. 常见排障与防超时续等

* **遇到 `[后台任务运行中 | job_id: ...]`**：说明任务已超过默认 120 秒软等待窗口但仍在后台正常跑，切勿重跑或让主大脑接手返工，直接调用 `wait_bridge_job(job_id="...", wait_sec=120)` 续等直至拿到完整结果（也可用 `list_bridge_jobs` 查看运行中任务）。
* **账户池误锁或触发 30 分钟熔断冷却**：额度充足但显示「已耗尽」时，可在控制台卡片点 **「解除熔断」**，或调用 `manage_quota_budget(action="unlock", engine="<pool>")`。
* **健康检查与熔断恢复**：运行 `check_bridge_health(deep=True)` 或控制台「CLI 体检」核验可执行文件路径、登录状态和可用模型；若接力链触发 `dirty_workspace_abort` 熔断，先检查 `git status` 确认半成品改动，再决定回滚或显式传 `allow_dirty_fallback=True` 续跑。

## 5. 开关与暂停多模型接力

* **控制台操作**：顶栏提供状态指示、「⏸ 暂停 / ▶ 启动」一键按钮及「■ 停止 (N)」活动任务终止按钮；「路由与配置」页提供独立的「首轮自动协作提醒 (`auto_hook_enabled`)」开关，点击即刻保存（暂停期间自动提醒同样不会触发）。
* **对话内切换**：用户说“暂停 / 启动 / 停止多模型 / 开关自动提醒 / 查看状态”时，统一调用 `control_bridge(action="pause" / "resume" / "stop" / "stop_all" / "status", auto_hook_enabled=...)`（`pause` 暂停新派单与自动提醒、`resume` 恢复启动、`stop` 按 `job_id` 停止单个运行中任务、`stop_all` 停止全部运行中任务、`status` 查询当前状态）；暂停期间严禁调用外部 CLI 工具，直接由主模型独立完成。

## 6. Antigravity 额度不足时的零费用替代（Gemini 桌面端 + 本地 CLI 闭环）

当 Antigravity 主大脑额度不足或耗尽时，首选 Gemini 桌面端做大脑、本地 CLI 施工的零 API 费用闭环；终端 `gemini` CLI 仅在持有 API Key 或企业 GCP 账号时可选。

### 6.1 首选零费用闭环（Gemini 桌面端做大脑 + `local-cli-bridge-helper` 终端施工）

完整四步命令行，与 Antigravity 共用同一份 `HANDOFF.md`、`quotas.json` 与 `stats.jsonl`，额度与战报跨端一致：

1. **摸底并打包**：`local-cli-bridge-helper scan --workspace . --task "摸底任务" --copy-desktop`（豆包摸底写入 `HANDOFF.md` 模块一，并把协作包复制到剪贴板；也可用 `local-cli-bridge-helper pack-desktop --workspace . --copy` 单独打包）。
2. **桌面端推演**：切到 Gemini 桌面端（Hydrogen / 共享屏幕）`Ctrl+V` 粘贴协作包，完成架构推演与共享屏幕排错，可借助其视觉能力分析截图；拿到规划后复制。
3. **方案回写**：`local-cli-bridge-helper apply-plan --workspace . --from-clipboard`，桌面端方案原子写回 `HANDOFF.md` 模块二。
4. **派施工与战报**：`local-cli-bridge-helper run-plan --workspace . --slice "切片 1"` 派本地 CLI 按切片施工；`local-cli-bridge-helper status --workspace .` 查看余量战报与开关状态。

### 6.2 可选终端大脑：`gemini` CLI（仅限 Gemini API Key / Vertex AI）

* Google 已停用个人账号（含 Google AI Pro 订阅）通过 OAuth 登录经典 `gemini` CLI，仅支持企业 / GCP 账号，或使用 Gemini API Key（AI Studio）与 Vertex AI。
* 仅当已配置 `GEMINI_API_KEY` 或企业 GCP Vertex AI 时，才运行 `scripts/setup-gemini-cli.ps1`（或 `.sh`）幂等同步 `~/.gemini/settings.json`（注册 relay MCP 服务）与 `~/.gemini/GEMINI.md`（写入省额度路由规则锚点块，自动保留用户自定义内容）；进入 `gemini` 后输入 `/mcp` 确认 relay 服务就绪。
