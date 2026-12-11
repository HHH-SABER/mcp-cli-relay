# 从单文件脚本迁移 & 开源脱敏指南

## 一、从单文件桥接迁移到安装包版本

如果你早期是在本地通过单个 `.py` 脚本挂载 `mcp_config.json`，迁移到标准安装包版本只需三步：

1. **安装可编辑包或正式包**
   ```bash
   pip install -e .
   ```
   安装完成后会注册命令行入口 `local-cli-bridge`，也支持 `python -m local_cli_bridge` 直接启动。

2. **更新客户端的 `mcp_config.json`**
   将原来的 `"command": "/path/to/python"` + `"args": ["/path/to/mcp_cli_bridge.py"]` 替换为：
   ```json
   {
     "mcpServers": {
       "local-cli-bridge": {
         "command": "local-cli-bridge",
         "args": [],
         "env": {
           "GEMINI_API_KEY": "your_gemini_api_key_here"
         },
         "disabled": false
       }
     }
   }
   ```
   或者使用虚拟环境中的 Python 解释器：`python -m local_cli_bridge`。

3. **（可选）全局启用路由规则**
   把 `examples/GEMINI.md` 的内容合并到你的全局规则文件（例如 `~/.gemini/config/AGENTS.md`）中，即可在所有项目工作区自动生效。

---

## 二、防止 `HANDOFF.md` 污染其他业务 Git 仓库

在全局规则生效后，每次运行 `scan_with_doubao` 或 `execute_with_qoder` 默认会在目标工作区生成 `HANDOFF.md`。为了避免把它误提交到业务仓库：

- **方案 A：配置全局 `.gitignore`（推荐）**
  ```bash
  git config --global core.excludesfile ~/.gitignore_global
  echo "HANDOFF.md" >> ~/.gitignore_global
  echo "bridge.config.json" >> ~/.gitignore_global
  ```
- **方案 B：把交接单放到专属忽略目录**
  通过环境变量 `BRIDGE_HANDOFF_PATH=.bridge/HANDOFF.md` 或工具参数 `handoff_path=".bridge/HANDOFF.md"` 集中存放。

---

## 三、上传 GitHub 前的隐私检查清单

在 `git push` 到公开仓库之前，建议固定检查以下几项：

1. **绝不提交真实配置与密钥**：确认 `mcp_config.json`、`bridge.config.json`、`.env`、`stats.jsonl` 均在 `.gitignore` 之中。
2. **排查个人路径与用户名**：全库搜索本机用户名（如 `C:\Users\<username>` 或 `/Users/<username>`）及私有工具目录，确保文档和配置示例全部使用占位符。
3. **清理实验性附件**：不要把包含个人账号截图、真实费用账单或未脱敏对话日志的 `.docx` / `.xlsx` 直接放进公开仓库。
