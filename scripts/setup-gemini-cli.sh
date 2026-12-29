#!/usr/bin/env bash
set -euo pipefail

PYTHON_EXE=""
INSTALL_CLI=false
GEMINI_DIR=""
DRY_RUN=false

usage() {
  cat <<'EOF'
用法: setup-gemini-cli.sh [选项]
  --python <path>     指定 Python 解释器路径（默认自动检测 python3/python）
  --install-cli       若未检测到 gemini CLI 则通过 npm 安装 @google/gemini-cli
  --gemini-dir <dir>  Gemini 配置目录（默认 ~/.gemini）
  --dry-run           仅预览，不写入文件
  -h, --help          显示本帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON_EXE="${2:?--python 需要一个路径参数}"; shift 2 ;;
    --install-cli) INSTALL_CLI=true; shift ;;
    --gemini-dir) GEMINI_DIR="${2:?--gemini-dir 需要一个目录参数}"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 1. 检测 gemini CLI
if command -v gemini >/dev/null 2>&1; then
  echo "已检测到 gemini CLI: $(command -v gemini)"
  GEMINI_VERSION="$(gemini --version 2>/dev/null | head -n 1 || true)"
  if [[ -n "${GEMINI_VERSION}" ]]; then
    echo "版本: ${GEMINI_VERSION}"
  fi
else
  if [[ "${INSTALL_CLI}" == true ]]; then
    if ! command -v npm >/dev/null 2>&1; then
      echo "错误: 未检测到 npm，请先安装 Node.js v20+（https://nodejs.org）后重试。" >&2
      exit 1
    fi
    echo "正在通过 npm 安装 gemini CLI..."
    npm install -g @google/gemini-cli
    echo "gemini CLI 安装完成。"
  else
    echo "警告: 未检测到 gemini CLI，请运行: npm install -g @google/gemini-cli" >&2
  fi
fi

# 2. 解析已安装 local_cli_bridge 的 Python 解释器
CANDIDATES=()
if [[ -n "${PYTHON_EXE}" ]]; then
  if [[ ! -x "${PYTHON_EXE}" ]]; then
    echo "错误: 指定的 Python 解释器不存在或不可执行: ${PYTHON_EXE}" >&2
    exit 1
  fi
  CANDIDATES+=("${PYTHON_EXE}")
fi
for name in python3 python; do
  if cmd_path="$(command -v "${name}" 2>/dev/null)"; then
    CANDIDATES+=("${cmd_path}")
  fi
done

if [[ ${#CANDIDATES[@]} -eq 0 ]]; then
  echo "错误: 未检测到可用的 Python 解释器，请先安装 Python 3.10+ 并运行: pip install -e \"${REPO_ROOT}\"" >&2
  exit 1
fi

PYTHON_BIN=""
for cand in "${CANDIDATES[@]}"; do
  if "${cand}" -c "import local_cli_bridge" >/dev/null 2>&1; then
    PYTHON_BIN="${cand}"
    break
  fi
done

USE_REPO_SRC=false
if [[ -z "${PYTHON_BIN}" ]]; then
  # 本地均未安装 local_cli_bridge，尝试借助仓库 src 目录
  FALLBACK_PY="${CANDIDATES[0]}"
  if [[ -n "${PYTHONPATH:-}" ]]; then
    export PYTHONPATH="${REPO_ROOT}/src:${PYTHONPATH}"
  else
    export PYTHONPATH="${REPO_ROOT}/src"
  fi
  if "${FALLBACK_PY}" -c "import local_cli_bridge" >/dev/null 2>&1; then
    PYTHON_BIN="${FALLBACK_PY}"
    USE_REPO_SRC=true
    echo "警告: 未安装 local_cli_bridge，已改用仓库源码目录: ${REPO_ROOT}/src" >&2
  else
    echo "错误: 未检测到已安装 local_cli_bridge 的 Python，请先运行: pip install -e \"${REPO_ROOT}\"" >&2
    exit 1
  fi
fi

# 3. 运行配置同步
CLI_ARGS=(-m local_cli_bridge.cli setup-gemini --python "${PYTHON_BIN}")
if [[ -n "${GEMINI_DIR}" ]]; then
  CLI_ARGS+=(--gemini-dir "${GEMINI_DIR}")
fi
if [[ "${DRY_RUN}" == true ]]; then
  CLI_ARGS+=(--dry-run)
fi

echo "运行配置同步: ${PYTHON_BIN} ${CLI_ARGS[*]}"
if ! "${PYTHON_BIN}" "${CLI_ARGS[@]}"; then
  echo "错误: setup-gemini 执行失败。" >&2
  exit 1
fi

# 4. 使用指引
echo ""
echo "=== Antigravity 额度不足快速切换指引 ==="
echo "1. 首选零 API 费用方案（Gemini 桌面端 + 本地 CLI 施工闭环）："
echo "   local-cli-bridge-helper scan --workspace . --task \"摸底任务\" --copy-desktop"
echo "   切到 Gemini 桌面端粘贴并获得方案后："
echo "   local-cli-bridge-helper apply-plan --workspace . --from-clipboard"
echo "   local-cli-bridge-helper run-plan --workspace . --slice \"切片 1\""
echo "   local-cli-bridge-helper status --workspace ."
echo "2. 若需终端运行 gemini CLI（个人账号 OAuth 已被官方停用）："
echo "   请设置 export GEMINI_API_KEY=... 后运行 gemini，进入后输入 /mcp 确认 relay 就绪。"
