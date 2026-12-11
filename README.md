# mcp-cli-relay (local-cli-bridge)

面向 Antigravity / Gemini 等 MCP 客户端的**跨平台多模型 CLI 桥接器**：将“主大脑架构规划”与“低成本本地 CLI 扫库 / 编码施工 / 多级自动降级”通过标准 stdio MCP 协议串联起来，大幅降低高阶模型额度消耗。

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

## 核心特性

- **一读二划三施工**：用 Doubao CLI 只读初筛全库与长文档，摘要写入 `HANDOFF.md`；主大脑仅依据交接单与核心文件规划；编码与批量测试交由 Qoder / WorkBuddy / 自定义 CLI 执行。
- **可插拔接力链与自动降级**：默认按 `qoder -> workbuddy -> gemini_api` 三级接力，支持通过 `BRIDGE_RELAY_CHAIN` 或 `bridge.config.json` 自定义顺序及额外 CLI 引擎（如 Codex、Claude Code 等）。
- **脏工作区熔断保护**：上游 CLI 若已修改代码再异常退出或超时，默认立即熔断停止向下接力，防止半成品冲突叠加。
- **跨平台进程树超时清理**：同时兼容 Windows（`CREATE_NEW_PROCESS_GROUP` + `taskkill /T`）与 macOS / Linux（`start_new_session` + `killpg`），杜绝 `.cmd` / 子进程超时残留。
- **原子化交接单与上下文注入**：基于 HTML 注释锚点 + 同目录临时文件原子替换更新 `HANDOFF.md`；支持追加模式、自定义路径防穿越校验，并在 Gemini API 兜底时自动注入核心源码片段。
- **深度健康检查与调用统计**：支持 CLI 版本与登录态轻量探测（脱敏输出），并将每次调用记录到轻量 JSONL 日志以汇总命中率与耗时。

## 架构概览

```mermaid
flowchart LR
    A["主大脑 (Antigravity / Gemini)"] -->|"1. 扫库/长文档"| B["scan_with_doubao"]
    B -->|"写入模块一"| H["HANDOFF.md"]
    H -->|"2. 窄视野规划"| A
    A -->|"写入模块二"| H
    A -->|"3. 多文件施工"| C["execute_with_qoder"]
    C -->|"Tier 1"| Q["Qoder CLI"]
    Q -->|"缺少CLI/额度不足/干净失败"| W["Tier 2: WorkBuddy CLI"]
    W -->|"干净失败"| G["Tier 3: Gemini REST API"]
    Q & W & G -->|"写入模块三"| H
```

更多机制细节请参阅 [架构设计与安全机制说明](./docs/architecture.md)。

## 快速开始

### 1. 安装

```bash
git clone https://github.com/HHH-SABER/mcp-cli-relay.git
cd mcp-cli-relay
pip install -e ".[dev]"
```

安装完成后，系统会提供 `local-cli-bridge` 命令（也支持 `python -m local_cli_bridge`）。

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
        "QODER_MODEL": "MiniMax-M4",
        "WORKBUDDY_MODEL": "glm-5.3",
        "WORKBUDDY_PERMISSION_MODE": "acceptEdits",
        "BRIDGE_RELAY_CHAIN": "qoder,workbuddy,gemini_api"
      },
      "disabled": false
    }
  }
}
```

> 若希望仅靠系统现有 CLI 运行而暂不启用第 3 级 API 兜底，可不填或留空 `GEMINI_API_KEY`。

### 3. （可选）启用全局或项目级路由规则

- 将 [examples/GEMINI.md](./examples/GEMINI.md) 复制到项目根目录，或合并进全局规则 `~/.gemini/config/AGENTS.md`，即可在任意项目自动触发多模型省额度路由。
- 在开发多项目时，建议参考 [迁移与隐私指南](./docs/migration-and-privacy.md) 将 `HANDOFF.md` 加入全局 `.gitignore`。

## 提供的 MCP 工具

| 工具名称 | 主要用途 | 关键新增参数 |
| :--- | :--- | :--- |
| `check_bridge_health` | 检查本地 CLI 可用性、模型配置与 API Key 状态 | `deep: bool = False`（开启轻量版本/登录态探测） |
| `scan_with_doubao` | 调用 Doubao CLI 只读检索全库或长文档并写入模块一 | `append: bool = False`, `handoff_path: str = ""` |
| `execute_with_workbuddy` | 显式调用腾讯 WorkBuddy (`codebuddy`) 执行任务并写入模块三 | `append: bool = False`, `handoff_path: str = ""` |
| `execute_with_qoder` | 按配置的接力链依次执行编码任务，含脏工作区熔断 | `context_files`, `allow_dirty_fallback`, `append`, `handoff_path` |
| `get_bridge_stats` | 读取近期 JSONL 日志并汇总调用次数、引擎分布与耗时 | `limit: int = 100` |

## 进阶配置：`bridge.config.json`

支持按以下优先级自动加载配置：**环境变量 > `BRIDGE_CONFIG_PATH` > `<workspace>/bridge.config.json` > `~/.local-cli-bridge/bridge.config.json` > 内置默认值**。

参考 [examples/bridge.config.example.json](./examples/bridge.config.example.json)，你可以自由调整超时时间、接力链顺序或接入自定义 CLI 引擎：

```json
{
  "relay_chain": ["qoder", "codex", "workbuddy", "gemini_api"],
  "custom_engines": {
    "codex": {
      "executables": ["codex"],
      "args": ["exec", "-C", "{workspace}", "-m", "{model}", "-"],
      "timeout_sec": 600,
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
