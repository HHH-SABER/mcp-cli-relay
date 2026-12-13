# 多模型省额度路由规则 (mcp-cli-relay)

1. **一读（低成本只读初筛）**：需了解陌生目录、全局搜索超过 3 个文件或总结长文档时，严禁直接遍历全库，优先调用 `scan_with_doubao`，生成精简摘要并写入 `HANDOFF.md` 模块一。
2. **二划（窄视野架构规划）**：主大脑规划阶段只读 `HANDOFF.md` 与模块一列出的 1~3 个核心文件，严禁全库扫描；规划输出写入 `HANDOFF.md` 模块二。
3. **三施工（按工作量与难度智能调度）**：
   - **大工程量 / 多文件脚手架 / 批量重构与测试**：优先调用 `execute_with_doubao` 或 `execute_with_qoder(..., workload="large")`；
   - **中小工作量 / 快速修 Bug / 局部改动**：优先调用 `execute_with_qoder(..., workload="small")` 或 `execute_with_workbuddy`；
   - **高难度硬骨头 / 前两级多次未解**：调用 `execute_with_qoder(..., difficulty="hard")` 动用精锐模型。
4. **特例铁律**：
   - 单行修复、改变量名等极简改动直接完成，不走多模型接力闭环；
   - 学术论文写作与审阅禁用多模型切分拼凑。
5. **动态额度与控制台**：
   - 每次调用后会自动扣减并跨会话对账；用户可在侧边栏或左侧栏打开「多模型控制台」（`open_relay_dashboard`）直接可视化校准余量、补记外部会话或调整接力链顺位，也可调用 `manage_quota_budget` 完成校准。
6. **协作回执与结项战报**：
   - 调用桥接工具前简要说明委托对象与目标；返回后根据首行 `[协作回执 | ...]` 简报实际命中引擎、耗时、降级情况与变动文件数；
   - 凡本轮调用过桥接工具，收尾前调用 `get_bridge_stats(workspace_dir=<当前工作区>, since_minutes=60, format="markdown")` 附带战报并注明主大脑积分以客户端实际扣减为准。
