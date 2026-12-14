#!/usr/bin/env bash
set -euo pipefail

PLUGIN_NAME="${1:-mcp-cli-relay}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_PLUGIN="${REPO_ROOT}/plugin"
TARGET_DIR="${HOME}/.gemini/config/plugins/${PLUGIN_NAME}"

if [[ ! -f "${SRC_PLUGIN}/plugin.json" ]]; then
  echo "Error: missing ${SRC_PLUGIN}/plugin.json" >&2
  exit 1
fi

rm -rf "${TARGET_DIR}"
mkdir -p "${TARGET_DIR}"
cp -R "${SRC_PLUGIN}/." "${TARGET_DIR}/"

PY_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python || true)}"
if [[ -n "${PY_BIN}" ]] && "${PY_BIN}" -c "import local_cli_bridge" >/dev/null 2>&1; then
  "${PY_BIN}" - "${TARGET_DIR}/mcp_config.json" "${PY_BIN}" <<'PY'
import json, sys
cfg_path, py_bin = sys.argv[1], sys.argv[2]
with open(cfg_path, "r", encoding="utf-8") as f:
    data = json.load(f)
data["mcpServers"]["relay"]["command"] = py_bin
data["mcpServers"]["relay"]["args"] = ["-m", "local_cli_bridge"]
with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
  echo "Configured local Python module: ${PY_BIN} -m local_cli_bridge"
elif command -v local-cli-bridge >/dev/null 2>&1; then
  BIN_PATH="$(command -v local-cli-bridge)"
  python3 - "${TARGET_DIR}/mcp_config.json" "${BIN_PATH}" <<'PY'
import json, sys
cfg_path, bin_path = sys.argv[1], sys.argv[2]
with open(cfg_path, "r", encoding="utf-8") as f:
    data = json.load(f)
data["mcpServers"]["relay"]["command"] = bin_path
data["mcpServers"]["relay"]["args"] = []
with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
  echo "Configured local executable: ${BIN_PATH}"
fi

if [[ -n "${PY_BIN}" ]] && [[ -f "${TARGET_DIR}/hooks.json" ]]; then
  "${PY_BIN}" - "${TARGET_DIR}/hooks.json" "${PY_BIN}" <<'PY'
import json, sys
hooks_path, py_bin = sys.argv[1], sys.argv[2]
with open(hooks_path, "r", encoding="utf-8") as f:
    data = json.load(f)
data["mcp-cli-relay-auto-route"]["PreInvocation"][0]["command"] = f'"{py_bin}" ./hooks/pre_invocation.py'
with open(hooks_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
  echo "Configured PreInvocation auto-route hook with: ${PY_BIN}"
fi

echo "Installed Antigravity plugin to: ${TARGET_DIR}"
