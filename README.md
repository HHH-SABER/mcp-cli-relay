# mcp-cli-relay (local-cli-bridge)

面向 Antigravity / Gemini 等 MCP 客户端的**跨平台多模型 CLI 桥接器**：将“高推理主大脑的架构规划”与“低成本本地 CLI 扫库 / 编码施工 / 多级自动降级”通过标准 stdio MCP 协议串联起来，大幅降低高阶模型额度消耗。

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

> **关于支持的 CLI 工具（重要说明）**：仓库内置的 `Doubao`、`Qoder`、`WorkBuddy` **只是开箱默认预设，并不限定这三款软件**。无论是前端扫库引擎（`scan_engine`），还是后端编码接力链（`relay_chain`），只要是支持非交互命令行调用（stdin 读入提示词）的任意 Agent CLI（如 **Claude Code、Codex CLI、Gemini CLI、Aider、OpenCode** 等），都可以通过 `bridge.config.json` 零改代码自由替换与编排。

---

## 多 Agent 协作思路（一读二划三施工）

这套桥接器背后是一套围绕 **“省额度 + 不降智”** 设计的多 Agent 协作工作流：

1. **一读（低成本只读初筛）**：遇到陌生目录、跨文件搜索或长文档时，主大脑不直接遍历全库，而是先调用只读扫描引擎（默认 `doubao`，可配置替换），将精确文件路径、行号和 300 字内逻辑摘要写入 `HANDOFF.md` 模块一。
2. **二划（窄视野架构规划）**：主大脑进入规划时，只读 `HANDOFF.md` 与【模块一】列出的 1~3 个核心文件，制定修改边界和原子化执行清单写入模块二。
3. **三施工（可配置多级接力）**：多文件编码与批量测试交由 `relay_chain` 接力执行，并把改动文件与自测日志写入模块三；主大脑终审时只查 `git diff` 与模块三日志。
4. **特例铁律**：极简修复（改变量名、单行语法错）直接单模型快速解决；学术论文与深度写作禁用多模型拼凑。

完整协作方法论、端到端任务走查及各主流 CLI 替换写法，请参阅 [**多 Agent 协作方法论与任意 CLI 替换指南**](./docs/workflow-guide.md)。

---

## 核心特性

- **全链路 CLI 可替换**：扫描引擎（`scan_engine` / `BRIDGE_SCAN_ENGINE`）与施工接力链（`relay_chain` / `BRIDGE_RELAY_CHAIN`）均支持接入 `custom_engines` 自定义命令行工具。
- **可插拔接力链与智能额度调控（v0.4.0）**：支持按工作量与难度（`workload` / `difficulty`）结合本地动态额度账本自动排兵布阵（大工程量优先 `doubao_code`，中小工作量优先高响应 `workbuddy`，高难度硬骨头启用 `qoder`）；遇缺失 CLI 或额度不足自动降级，低余额自动降权让路。
- **脏工作区熔断与只读监测**：上游编码 CLI 若已修改代码再异常退出或超时，默认立即熔断停止继续接力；只读扫描前后自动做 Git 快照比对并提示意外改动。
- **跨平台进程树超时清理**：同时兼容 Windows（`CREATE_NEW_PROCESS_GROUP` + `taskkill /T`）与 macOS / Linux（`start_new_session` + `killpg`），杜绝子进程超时残留。
- **原子化交接单管理**：基于 HTML 注释锚点 + 同目录临时文件原子替换更新 `HANDOFF.md`，支持追加模式（`append=True`）与工作区路径防穿越校验。
- **深度健康检查与协作战报**：支持 CLI 版本与登录态轻量探测（脱敏输出）；自动解析各 CLI 的 JSON 用量与 `Git` 文件变动数，在每次工具返回顶部附带单行 `[协作回执]`，并支持通过 `get_bridge_stats(format="markdown")` 一键输出协作分工与积分参考战报。
- **原生交互式 MCP App 控制台（v0.6.0–v0.10.0）**：内置 `open_relay_dashboard`（支持 Antigravity 对话内嵌、侧边栏 `+` 菜单及左侧全局入口），提供额度总览与一键校准、跨会话战报明细、接力顺位配置、分级双开关（`relay_enabled` / `auto_hook_enabled` 与顶栏 `⏸ 暂停 / ▶ 启动` 双向联动及 `■ 停止 (N)` 活动任务终止）和 CLI 体检 4 大面板，面板交互零主模型 Token 消耗。
- **Gemini 桌面端 / CLI 闭环集成（v0.10.0）**：新增 `local-cli-bridge-helper` 终端助手（`scan` / `pack-desktop` / `apply-plan` / `run-plan` / `status`）与 `scripts/setup-gemini-cli.{ps1,sh}`，与 Antigravity 共用 `HANDOFF.md`、`quotas.json` 和 `stats.jsonl`。
- **标准 Antigravity Plugin 形态**：仓库内置 `plugin/` 目录与跨平台一键安装脚本（`scripts/install-plugin.ps1` / `install-plugin.sh`），支持一键启停整套 MCP 工具、省额度路由规则与 Skill。

---

## 架构概览

```mermaid
flowchart LR
    A["主大脑 (Antigravity / Gemini)"] -->|"1. 扫库/长文档"| B["scan_with_doubao (scan_engine)"]
    B -->|"只读摘要写入模块一"| H["HANDOFF.md"]
    H -->|"2. 窄视野规划"| A
    A -->|"原子清单写入模块二"| H
    A -->|"3. 多文件施工"| C["execute_with_qoder (智能接力链)"]
    C -->|"大工程/主力"| D["Doubao Code CLI"]
    D -->|"失败/中小活优先"| W["WorkBuddy CLI"]
    W -->|"高难度/兜底"| Q["Qoder CLI"]
    Q -->|"干净失败"| G["Gemini REST API"]
    D & W & Q & G -->|"写入模块三 + 自动记账"| H
```

更多安全机制细节请参阅 [架构设计与安全机制说明](./docs/architecture.md)。

---

## 快速开始

### 1. 安装（通用 MCP 或 Antigravity Plugin）

```bash
git clone https://github.com/HHH-SABER/mcp-cli-relay.git
cd mcp-cli-relay
pip install -e ".[dev]"
```

安装完成后，系统会提供 `local-cli-bridge` 命令（也支持 `python -m local_cli_bridge`）。

如果你使用 **Antigravity IDE**，推荐直接一键安装为标准 **Antigravity Plugin**（自动挂载原生「多模型控制台」MCP App + 省额度路由规则 + Skill，可在 Customizations 页面一键开关）：

```powershell
# Windows (PowerShell)
.\scripts\install-plugin.ps1
```

```bash
# macOS / Linux
bash ./scripts/install-plugin.sh
```

### 2. 配置 MCP 客户端

参考 [examples/mcp_config.example.json](./examples/mcp_config.example.json)，在你的 MCP 配置文件（如 `~/.gemini/config/mcp_config.json`）中添加：

```json
{
  "mcpServers": {
    "local-cli-bridge": {
      "command": "local-cli-bridge",
      "args": [],
      "env": {
        "GEMINI_API_KEY": "your_gemini_api_key_here",
        "GEMINI_FALLBACK_MODEL": "gemini-4-hydrogen",
        "DOUBAO_MODEL": "person-deepseek-v4-1-flash-261017",
        "DOUBAO_SCAN_EFFORT": "medium",
        "DOUBAO_CODE_EFFORT": "max",
        "QODER_MODEL": "MiniMax-M4",
        "WORKBUDDY_MODEL": "glm-5.3-flash",
        "WORKBUDDY_PERMISSION_MODE": "acceptEdits",
        "BRIDGE_RELAY_CHAIN": "doubao_code,workbuddy,qoder,gemini_api"
      },
      "disabled": false
    }
  }
}
```

> 若只使用本地已安装的其他 CLI（如 Claude Code / Codex / Gemini CLI）而暂不启用 API 兜底，可不填或留空 `GEMINI_API_KEY`。

### 3. （可选）启用全局或项目级路由规则

- 将 [examples/GEMINI.md](./examples/GEMINI.md) 复制到项目根目录，或合并进全局规则 `~/.gemini/config/AGENTS.md`，即可在任意项目自动触发多模型省额度路由。
- 在开发多项目时，建议参考 [迁移与隐私指南](./docs/migration-and-privacy.md) 将 `HANDOFF.md` 加入全局 `.gitignore`。

---

## 提供的 MCP 工具

| 工具名称 | 主要用途 | 关键参数 |
| :--- | :--- | :--- |
| `check_bridge_health` | 检查内置/自定义 CLI 可用性、额度账本、接力链与 API Key 状态 | `deep: bool = False`（开启版本、登录态与可用模型列表核验） |
| `scan_with_doubao` | 调用配置的只读扫描引擎（默认 Doubao，可替换为任意自定义 CLI）写入模块一 | `append: bool = False`, `handoff_path: str = ""` |
| `execute_with_doubao` | 显式调用豆包编码模式（默认 `DeepSeek V4.1 Flash --effort max`）执行大工程量施工 | `effort`, `append`, `handoff_path` |
| `execute_with_workbuddy` | 显式调用 WorkBuddy (`codebuddy`, 默认 `glm-5.3-flash`) 执行中小工作量任务 | `append: bool = False`, `handoff_path: str = ""` |
| `execute_with_qoder` | 按工作量/难度与剩余额度智能调度接力链执行编码任务，含脏工作区熔断 | `workload`, `difficulty`, `preferred_engine`, `context_files`, `allow_dirty_fallback` |
| `manage_quota_budget` | 查询、校准、补记外部消耗、解除熔断或跨会话对账各 CLI 账户池积分（支持内嵌交互面板） | `action` (`status`/`set`/`deduct`/`unlock`/`reconcile`), `engine`, `remaining`, `amount` |
| `get_bridge_stats` | 汇总跨会话调用次数、引擎分布、Tokens、记扣及剩余额度；`format="markdown"` 输出战报 | `limit`, `workspace_dir`, `since_minutes`, `since_calibration`, `format` |
| `wait_bridge_job` / `list_bridge_jobs` | 续等超过 120s 软等待转为后台执行的任务，彻底避免宿主 MCP 180s 超时断连与返工 | `job_id`, `wait_sec` |
| `open_relay_dashboard` | 打开原生交互式「多模型控制台」MCP App（`aux_pane` + `global` 双入口） | `tab` (`overview`/`stats`/`routing`/`health`), `workspace_dir` |

---

## 进阶配置：`bridge.config.json`（自由替换 CLI）

支持按以下优先级自动加载配置：**环境变量 > `BRIDGE_CONFIG_PATH` > `<workspace>/bridge.config.json` > `~/.local-cli-bridge/bridge.config.json` > 内置默认值**。

参考 [examples/bridge.config.example.json](./examples/bridge.config.example.json)，你可以把扫描层和施工链换成任意其他 Agent CLI：

```json
{
  "scan_engine": "gemini_cli",
  "relay_chain": ["claude_code", "codex", "gemini_api"],
  "custom_engines": {
    "claude_code": {
      "executables": ["claude"],
      "args": ["-p", "--model", "{model}"],
      "timeout_sec": 600,
      "model": ""
    },
    "codex": {
      "executables": ["codex"],
      "args": ["exec", "-C", "{workspace}", "-m", "{model}", "-"],
      "timeout_sec": 600,
      "model": ""
    },
    "gemini_cli": {
      "executables": ["gemini"],
      "args": ["-p", "-", "-m", "{model}"],
      "timeout_sec": 300,
      "model": ""
    }
  }
}
```

## 运行单元测试

```bash
pytest -v
```

## 开源协议

本项目基于 [GNU General Public License v3.0](./LICENSE) 开源。
