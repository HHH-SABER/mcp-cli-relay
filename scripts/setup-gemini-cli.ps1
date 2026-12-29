param(
    [string]$PythonExe = "",
    [switch]$InstallCli,
    [string]$GeminiDir = "",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot

# 1. 检测 gemini CLI
$GeminiCmd = Get-Command gemini -ErrorAction SilentlyContinue
if ($GeminiCmd) {
    $GeminiVersion = ""
    try {
        $GeminiVersion = (& gemini --version 2>$null | Select-Object -First 1)
    } catch {
        $GeminiVersion = ""
    }
    if ($GeminiVersion) {
        Write-Host "已检测到 gemini CLI: $GeminiVersion ($($GeminiCmd.Source))" -ForegroundColor Cyan
    } else {
        Write-Host "已检测到 gemini CLI: $($GeminiCmd.Source)" -ForegroundColor Cyan
    }
} else {
    if ($InstallCli) {
        if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
            throw "未检测到 npm，请先安装 Node.js v20+（https://nodejs.org）后重试。"
        }
        Write-Host "正在通过 npm 安装 gemini CLI..." -ForegroundColor Cyan
        npm install -g @google/gemini-cli
        if ($LASTEXITCODE -ne 0) {
            throw "npm install -g @google/gemini-cli 失败（退出码 $LASTEXITCODE）。"
        }
        Write-Host "gemini CLI 安装完成。" -ForegroundColor Green
    } else {
        Write-Warning "未检测到 gemini CLI，请运行: npm install -g @google/gemini-cli"
    }
}

# 2. 解析已安装 local_cli_bridge 的 Python 解释器
$PythonCandidates = @()
if ($PythonExe) {
    if (-not (Test-Path $PythonExe)) {
        throw "指定的 Python 解释器不存在: $PythonExe"
    }
    $PythonCandidates += $PythonExe
}
foreach ($Name in @("python", "py")) {
    $Cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($Cmd) { $PythonCandidates += $Cmd.Source }
}

if ($PythonCandidates.Count -eq 0) {
    throw "未检测到可用的 Python 解释器，请先安装 Python 3.10+ 并运行: pip install -e `"$RepoRoot`""
}

$ResolvedPython = ""
foreach ($Candidate in $PythonCandidates) {
    & $Candidate -c "import local_cli_bridge" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $ResolvedPython = $Candidate
        break
    }
}

$UseRepoSrc = $false
if (-not $ResolvedPython) {
    # 本地均未安装 local_cli_bridge，尝试借助仓库 src 目录
    $FallbackPython = $PythonCandidates[0]
    $PrevPythonPath = $env:PYTHONPATH
    $env:PYTHONPATH = if ($PrevPythonPath) { "$RepoRoot\src;$PrevPythonPath" } else { "$RepoRoot\src" }
    & $FallbackPython -c "import local_cli_bridge" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $ResolvedPython = $FallbackPython
        $UseRepoSrc = $true
        Write-Host "未安装 local_cli_bridge，已改用仓库源码目录: $RepoRoot\src" -ForegroundColor Yellow
    } else {
        $env:PYTHONPATH = $PrevPythonPath
        throw "未检测到已安装 local_cli_bridge 的 Python，请先运行: pip install -e `"$RepoRoot`""
    }
}

# 3. 运行配置同步
$CliArgs = @("-m", "local_cli_bridge.cli", "setup-gemini", "--python", $ResolvedPython)
if ($GeminiDir) { $CliArgs += @("--gemini-dir", $GeminiDir) }
if ($DryRun) { $CliArgs += "--dry-run" }

Write-Host "运行配置同步: $ResolvedPython $($CliArgs -join ' ')" -ForegroundColor Cyan
& $ResolvedPython @CliArgs
$ExitCode = $LASTEXITCODE
if ($UseRepoSrc) { $env:PYTHONPATH = $PrevPythonPath }
if ($ExitCode -ne 0) {
    throw "setup-gemini 执行失败（退出码 $ExitCode）。"
}

# 4. 使用指引
Write-Host ""
Write-Host "=== Antigravity 额度不足快速切换指引 ===" -ForegroundColor Green
Write-Host "1. 首选零 API 费用方案（Gemini 桌面端 + 本地 CLI 施工闭环）："
Write-Host "   local-cli-bridge-helper scan --workspace . --task `"摸底任务`" --copy-desktop"
Write-Host "   （豆包摸底写入模块一，并直接把协作包复制到剪贴板）"
Write-Host "   切到 Gemini 桌面端（Hydrogen / 共享屏幕）Ctrl+V 粘贴，拿到规划后复制，再运行："
Write-Host "   local-cli-bridge-helper apply-plan --workspace . --from-clipboard"
Write-Host "   派本地 CLI 施工："
Write-Host "   local-cli-bridge-helper run-plan --workspace . --slice `"切片 1`""
Write-Host "   查看余量战报："
Write-Host "   local-cli-bridge-helper status --workspace ."
Write-Host "2. 若需在终端运行 gemini CLI："
Write-Host "   Google 已停用个人账号 OAuth 登录 gemini CLI（仅支持企业/GCP 账号，或使用 Gemini API Key / Vertex AI）。"
Write-Host "   如需使用请先设置: `$env:GEMINI_API_KEY = `<你的 API Key`>"
Write-Host "   进入 gemini 后输入 /mcp 确认 relay 服务已挂载就绪。"
