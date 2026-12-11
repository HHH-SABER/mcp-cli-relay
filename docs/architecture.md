# 架构设计与安全机制说明

`local-cli-bridge` 的核心目标，是把**高推理成本的主大脑模型**（如 Antigravity / Gemini）与**低成本本地 CLI 引擎**（Doubao、Qoder、WorkBuddy 或自定义 CLI）通过标准 stdio MCP 协议解耦串联起来，利用 `HANDOFF.md` 充当窄带宽交接契约，避免主大脑在全库扫描和重复编码中消耗过量上下文额度。

## 整体调度与接力流程

```mermaid
flowchart TD
    User["用户提出需求"] --> Brain{"主大脑判断任务类型"}
    Brain -->|"极简修复 / 论文直出"| Direct["主大脑单模型直接处理"]
    Brain -->|"陌生目录 / 长文档 / 跨文件搜索"| Scan["scan_with_doubao (只读初筛)"]
    Scan -->|"Git 快照校验无意外修改"| H1["原子更新 HANDOFF.md 模块一"]
    H1 --> Plan["主大脑仅读 HANDOFF.md + 1~3 个核心文件"]
    Plan --> H2["写入 模块二：架构规划与原子清单"]
    H2 --> Relay["execute_with_qoder (可配置接力链)"]

    Relay --> T1["Tier 1: Qoder CLI"]
    T1 -->|"成功"| H3["写入 模块三：施工结果与自测日志"]
    T1 -->|"失败"| Dirty{"检查失败前 Git 状态变化"}
    Dirty -->|"存在脏改动且未授权强行接力"| Abort["熔断停止：交回主大脑人工处理"]
    Dirty -->|"missing_cli / auth_or_quota / 工作区干净"| T2["Tier 2: WorkBuddy CLI"]
    T2 -->|"成功"| H3
    T2 -->|"失败且工作区干净"| T3["Tier 3: Gemini REST API 兜底"]
    T3 -->|"携带 HANDOFF + 核心源码生成补丁"| H3
    T3 -->|"失败"| Fail["返回完整三级降级追踪"]
```

## 关键安全与工程设计

1. **进程树级超时清理（`runner.py`）**
   - Windows 下调用 `.cmd` / `.bat` 封装的 CLI 时，普通 `subprocess.run(..., timeout=...)` 只会终止外层 `cmd.exe`，底层子进程可能残留。
   - 本项目在 Windows 启用 `CREATE_NEW_PROCESS_GROUP`，超时后执行 `taskkill /F /T /PID`；在 macOS / Linux 启用 `start_new_session=True`，超时后按进程组先 `SIGTERM` 再 `SIGKILL`。
2. **脏工作区熔断保护（`engines.py`）**
   - 若上游编码 CLI 因登录失效或找不到二进制文件而失败，可安全接力下一级；
   - 若上游 CLI 已经修改了项目文件后才报错或超时（`exit_code` 非 0 且 `git status --porcelain` 新增变更），默认立即熔断接力，避免下一级引擎在半成品改动上叠加冲突。
3. **交接单注释锚点与路径防穿越（`handoff.py`）**
   - 采用 `<!-- BRIDGE_MODULE_X_START -->` / `<!-- BRIDGE_MODULE_X_END -->` 精确锚定三块区域，既兼容旧版无锚点模板，也不会破坏文末自定义的 `## 备注` 章节。
   - `handoff_path` 会通过 `Path.resolve()` 与 `relative_to(workspace)` 强校验，拒绝 `../` 或跨目录写入；落盘使用同目录临时文件 + `os.replace()` 原子替换。
4. **API 兜底上下文补充（`engines.py`）**
   - 当全部本地 CLI 不可用而落入 Gemini REST API 时，除发送 `HANDOFF.md` 外，还会自动读取显式传入的 `context_files`（或从 `HANDOFF.md` 中自动提取最多 3 个引用文件），并严格限制单文件与总字符上限。
