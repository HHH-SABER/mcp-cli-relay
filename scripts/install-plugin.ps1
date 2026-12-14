param(
    [string]$PythonExe = "",
    [string]$PluginName = "mcp-cli-relay"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SourcePlugin = Join-Path $RepoRoot "plugin"
if (-not (Test-Path (Join-Path $SourcePlugin "plugin.json"))) {
    throw "未找到插件清单: $SourcePlugin\plugin.json"
}

$TargetDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\$PluginName"
New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
Copy-Item -Path (Join-Path $SourcePlugin "*") -Destination $TargetDir -Recurse -Force

# Determine best local command for installed plugin without modifying git-tracked portable template
$ResolvedPython = $PythonExe
if (-not $ResolvedPython) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd) { $ResolvedPython = $pyCmd.Source }
}

$UseLocalPython = $false
if ($ResolvedPython -and (Test-Path $ResolvedPython)) {
    & $ResolvedPython -c "import local_cli_bridge" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $UseLocalPython = $true
    }
}

$InstalledMcpPath = Join-Path $TargetDir "mcp_config.json"
$McpObj = Get-Content $InstalledMcpPath -Raw -Encoding UTF8 | ConvertFrom-Json

if ($UseLocalPython) {
    $McpObj.mcpServers.relay.command = $ResolvedPython
    $McpObj.mcpServers.relay.args = @("-m", "local_cli_bridge")
    Write-Host "已配置使用本地 Python 模块: $ResolvedPython -m local_cli_bridge" -ForegroundColor Cyan
} elseif (Get-Command local-cli-bridge -ErrorAction SilentlyContinue) {
    $exePath = (Get-Command local-cli-bridge).Source
    $McpObj.mcpServers.relay.command = $exePath
    $McpObj.mcpServers.relay.args = @()
    Write-Host "已配置使用本地可执行文件: $exePath" -ForegroundColor Cyan
} elseif (Get-Command uvx -ErrorAction SilentlyContinue) {
    Write-Host "已保留默认 uvx 跨平台拉取模式" -ForegroundColor Cyan
} else {
    Write-Warning "未检测到已安装 local_cli_bridge 的 Python 或 uvx，请先运行: pip install -e `"$RepoRoot`""
}

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($InstalledMcpPath, ($McpObj | ConvertTo-Json -Depth 10), $Utf8NoBom)

$InstalledHooksPath = Join-Path $TargetDir "hooks.json"
if ($UseLocalPython -and (Test-Path $InstalledHooksPath)) {
    $HooksObj = Get-Content $InstalledHooksPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $PyCmdPart = if ($ResolvedPython -match '\s') { "`"$ResolvedPython`"" } else { $ResolvedPython }
    $HooksObj.'mcp-cli-relay-auto-route'.PreInvocation[0].command = "$PyCmdPart hooks/pre_invocation.py"
    [System.IO.File]::WriteAllText($InstalledHooksPath, ($HooksObj | ConvertTo-Json -Depth 10), $Utf8NoBom)
    Write-Host "已配置 PreInvocation 自动路由钩子使用: $ResolvedPython" -ForegroundColor Cyan
}

Write-Host "插件已安装到: $TargetDir" -ForegroundColor Green
Write-Host "请在 Antigravity 的 Customizations 页面启用/查看 $PluginName。"
