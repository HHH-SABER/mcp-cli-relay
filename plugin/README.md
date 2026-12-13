# mcp-cli-relay (Antigravity 标准插件版)

本目录是 `mcp-cli-relay` 的标准 Antigravity Plugin 打包目录，启用后将在 Antigravity 中提供：

- **原生交互式「多模型控制台」**（支持聊天内嵌、右侧边栏 `+` 菜单及左侧全局入口）：可视化管理各 CLI 账户池余量、查看跨会话消耗战报、一键调整接力顺位并做 CLI 健康体检（面板交互零主模型 Token 消耗）。
- **省额度协同工作流规则**（`rules/AGENTS.md`）：随插件开关一键启用或停用，不污染全局其他配置。
- **排障与替换指引 Skill**（`skills/multi-model-relay/SKILL.md`）。

## 一键安装到本机 Antigravity

- **Windows (PowerShell)**:
  ```powershell
  .\scripts\install-plugin.ps1
  ```
- **macOS / Linux**:
  ```bash
  bash ./scripts/install-plugin.sh
  ```

安装后即可在 Antigravity 的 **Customizations / Plugins** 页面一键开关 `mcp-cli-relay`。
