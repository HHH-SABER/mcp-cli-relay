# 多 Agent 协作方法论与任意 CLI 替换指南

`mcp-cli-relay` 不只是一个 MCP 进程桥接器，它背后是一套经过实践验证的**“高智商主大脑规划 + 低成本外部 CLI 扫库与施工”**多 Agent 协作范式。核心目标是：**在不牺牲架构质量的前提下，把高阶主模型的 Token 消耗压到最低。**

---

## 一、三层角色分工（一读二划三施工）

| 阶段 | 负责角色 | 核心职责 | 视野与成本特征 |
| :--- | :--- | :--- | :--- |
| **一读：前端初筛** | 低成本扫库引擎（默认 `doubao`，可替换） | 只读检索陌生目录、搜索跨文件逻辑、总结长文档，并将精确文件路径、行号与 300 字内摘要写入 `HANDOFF.md` 模块一 | 允许吞吐大上下文，单次成本极低；禁止改代码 |
| **二划：架构规划与终审** | 高智商主大脑（Antigravity / Gemini 等） | **只读 `HANDOFF.md` 与模块一列出的 1~3 个核心文件**，制定修改边界、原子化执行清单与验收标准，写入模块二；施工完成后只审 `git diff` 与模块三日志 | 窄视野高推理密度，避免主大脑直接遍历全库浪费高阶额度 |
| **三施工：多文件编码与单测** | 可配置的接力引擎链（`relay_chain`，可替换） | 依据模块二清单批量改文件、写单测、跑测试，并把改动文件与自测结果写回 `HANDOFF.md` 模块三 | 支持多级自动降级；若前一级改脏工作区再报错则自动熔断 |

---

## 二、四条核心工程纪律

1. **视野围栏（Context Fence）**
   - 主大脑进入规划阶段时，严禁自己去 `grep` / 遍历整个仓库；只读 `HANDOFF.md` 和【模块一】点名的 1~3 个核心文件。
   - 终审时，主大脑只查 `git diff` 和【模块三】自测日志，不重复通读所有被修改文件。
2. **`HANDOFF.md` 窄带宽交接契约**
   - 三个模块（初筛摘要 / 架构规划 / 施工与自测）分别由 HTML 注释锚点锁定，彼此独立更新、互不覆盖；支持 `append=True` 追加多轮记录。
3. **两条“特例铁律”（避免过度调度）**
   - **极简改动不走闭环**：改变量名、修单行语法错直接由主模型或单句 CLI 快速完成，不做扫库→规划→交接。
   - **学术论文 / 深度长文写作禁用多模型切分**：不要切给轻量模型拼凑，直接在主模型单线输出，保证跨章节逻辑连贯与文风严谨。
4. **安全底线与上下文重置**
   - 只读扫描前后自动做 `git status --porcelain` 快照比对，一旦扫描期间发生意外文件改动会直接给出警告；
   - 施工接力若检测到上游 CLI 修改了文件后崩溃，默认立即熔断交回主大脑，不在半成品上盲目叠加二次修改；
   - 每验收完一个独立功能，开启一个 **New Conversation** 重置主大脑上下文，防止历史对话雪球越滚越大。

---

## 三、端到端实战走查示例

假设你要给一个陌生项目“增加支持 Redis 缓存的限流中间件”：

1. **Step 1（扫库）**：主大脑调用 `scan_with_doubao(workspace_dir="...", task="定位请求入口、中间件注册位置与现有配置加载方式")`。扫描引擎只读检索后，把 `src/app.py:24-60`、`src/middleware.py:10-85` 和 200 字结构摘要写入 `HANDOFF.md` 模块一。
2. **Step 2（规划）**：主大脑只读 `HANDOFF.md` 和上述 2 个文件，确定接口设计与测试要求，把 3 条原子化改动步骤写进 `HANDOFF.md` 模块二。
3. **Step 3（接力施工）**：主大脑调用 `execute_with_qoder(workspace_dir="...", task="按 HANDOFF.md 模块二实现限流中间件并补齐 pytest 用例，跑完测试写回模块三")`。若 Tier 1 额度用尽，桥接器在确认工作区干净后自动接力 Tier 2 完成施工并写入模块三。
4. **Step 4（终审与战报）**：主大脑检查 `git diff` 和模块三测试输出，最后调用 `get_bridge_stats(workspace_dir="...", since_minutes=60, format="markdown")`，把真实的分工与消耗战报附在结项回复末尾，并提醒开启 **New Conversation** 进入下一个需求。

---

## 四、协作过程透明化与积分战报机制（v0.3.0）

每次工具返回和 `HANDOFF.md` 写入顶部都会自动附带一行硬数据回执：

```text
[协作回执 | 引擎: Tier 1 Qoder CLI (MiniMax-M4) | 耗时: 12.4s | 变动文件: 3 | 官方积分: 0.25 | 参考倍率: 0.25x | Tokens: in=3200/out=850]
```

- **真实用量提取**：开启 `"json_output_mode": true`（默认开启）时，自动从 Qoder / WorkBuddy 的 JSON 输出提取 `usage`、`total_credits`、`total_cost_usd`（含 WorkBuddy `providerData.rawUsage.credit`），从 Doubao 提取 `tool_calls` 次数，从 Gemini REST API 提取 `usageMetadata`。
- **参考倍率折算与本地额度账本（v0.4.0）**：可在 `bridge.config.json` 的 `credit_multipliers` 中按模型名或引擎名配置参考积分倍率；通过 `manage_quota_budget(action="set", ...)` 登记初始余额后，每次执行都会自动扣减（优先采用官方返回积分，其次采用参考倍率），战报底部同步展示各池子参考余量。主大脑自身消耗的宿主平台积分因客户端不对外暴露，战报中会标注“以宿主客户端实际扣减为准”。

### 智能额度调度策略（`(workload, difficulty)` + 水位保护）

调用 `execute_with_qoder` 时可通过 `workload`（`"small"` / `"medium"` / `"large"` / `"auto"`）和 `difficulty`（`"normal"` / `"hard"`）自动选择最优顺位：

- **`workload="large"`（大工程量）**：优先派出高余额主力（默认 `doubao_code`，如 `DeepSeek V4.1 Flash --effort max`），其次 `workbuddy` → `qoder`；
- **`workload="small"` / `"medium"`（中小工作量）**：优先派出高响应引擎（默认 `workbuddy` / `glm-5.3-flash`）；当账本检测到其余额跌破 `low_threshold` 时，自动将主力池提至前面；
- **`difficulty="hard"`（高难度硬骨头）**：优先启用精锐编码模型（默认 `qoder` / `MiniMax-M4`），并在发生 `auth_or_quota` 报错或余额跌破 `critical_threshold` 时自动退让降级。

---

## 五、如何替换为任意其他 Agent CLI（不限豆包 / Qoder / WorkBuddy）

`doubao`、`qoder`、`workbuddy` 只是**开箱即用的默认预设**。只要你手头有支持**非交互命令行调用（从 stdin 读取提示词）**的任意编码或对话 CLI——例如 **Claude Code、OpenAI Codex CLI、Gemini CLI、Aider、OpenCode** 等——都可以直接在 `bridge.config.json` 中零改代码替换：

- **替换施工接力链**：修改 `relay_chain`，按你偏好的优先级排列引擎名称（支持内置 `qoder`、`workbuddy`、`gemini_api` 与任意 `custom_engines` 键名）。
- **替换前端扫描引擎**：设置 `scan_engine`（或环境变量 `BRIDGE_SCAN_ENGINE`）为你定义在 `custom_engines` 里的轻量引擎名称。

### 常见 CLI 接入参考片段

> 不同 CLI 版本参数可能随升级微调，配置前建议在本机执行 `<cli> --help` 核实非交互与工作区参数。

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
    },
    "aider": {
      "executables": ["aider"],
      "args": ["--yes-always", "--message-file", "-"],
      "timeout_sec": 600,
      "model": ""
    }
  }
}
```

占位符说明：
- `{workspace}`：自动替换为当前调用的工作区绝对路径；
- `{model}`：自动替换为工具参数 `model` 或该自定义引擎配置中的默认 `model`（当 `model` 为空时，会自动跳过孤立的 `-m {model}` / `--model {model}` 成对参数）；
- 提示词正文会通过 `stdin` 传入子进程，避免命令行长度限制或引号转义问题。
