"""Configuration loading, cross-platform CLI discovery, and API key checks."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from .quota import default_quota_path

MAX_OUTPUT_CHARS = 16000
DOUBAO_TIMEOUT_SEC = 240
CODING_CLI_TIMEOUT_SEC = 600
GEMINI_API_TIMEOUT_SEC = 120
HEALTH_PROBE_TIMEOUT_SEC = 10
DEFAULT_MCP_SOFT_WAIT_SEC = 120
MAX_MCP_SOFT_WAIT_SEC = 150

DEFAULT_DOUBAO_MODEL = "person-deepseek-v4-1-flash-261017"
DEFAULT_DOUBAO_SCAN_EFFORT = "medium"
DEFAULT_DOUBAO_CODE_MODEL = "person-deepseek-v4-1-flash-261017"
DEFAULT_DOUBAO_CODE_EFFORT = "max"
DEFAULT_DOUBAO_CODE_PERMISSION_MODE = "always_allow"
DEFAULT_QODER_MODEL = "MiniMax-M4"
DEFAULT_QODER_HARD_MODEL = ""
DEFAULT_QODER_HARD_EFFORT = "high"
DEFAULT_WORKBUDDY_MODEL = "kimi-k3.2-flash"
DEFAULT_WORKBUDDY_FALLBACK_MODEL = "deepseek-v4.1-flash"
DEFAULT_WORKBUDDY_PERMISSION_MODE = "acceptEdits"
DEFAULT_WORKBUDDY_HARD_MODEL = "deepseek-v4-pro"
DEFAULT_WORKBUDDY_HARD_EFFORT = "high"
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-4-hydrogen"
DEFAULT_LOCAL_LLM_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_LOCAL_LLM_MODEL = ""
DEFAULT_LOCAL_LLM_SCAN_MODEL = ""
DEFAULT_LOCAL_LLM_TIMEOUT_SEC = 180
DEFAULT_SCAN_ENGINE = "doubao"
DEFAULT_RELAY_CHAIN: tuple[str, ...] = ("doubao_code", "workbuddy", "qoder", "gemini_api")
DEFAULT_HANDOFF_REL_PATH = "HANDOFF.md"
DEFAULT_CREDIT_MULTIPLIERS: dict[str, float] = {
    "doubao": 0.01,
    "doubao_code": 0.05,
    "person-deepseek-v4-1-flash-261017": 0.01,
    "person-deepseek-v4-1-flash-261214": 0.01,
    "qoder": 0.16,
    "MiniMax-M4": 0.16,
    "workbuddy": 0.1,
    "glm-5.3-flash": 0.08,
    "glm-5.3": 0.25,
    "kimi-k3.2-flash": 0.1,
    "deepseek-v4.1-flash": 0.1,
    "deepseek-v4-pro": 0.3,
    "glm-5.4": 0.3,
    "kimi-k3.1-pro": 0.3,
    "local_llm": 0.0,
    "gemini_api": 1.0,
}

_PLACEHOLDER_MARKERS = (
    "替换为",
    "your_",
    "your-",
    "placeholder",
    "api_key_here",
    "xxx",
    "changeme",
    "example",
)


def default_stats_path() -> Path:
    """Return the default JSONL statistics path in the user's home directory."""
    return Path.home() / ".local-cli-bridge" / "stats.jsonl"


def default_config_path() -> Path:
    """Return the default global user bridge.config.json path."""
    return Path.home() / ".local-cli-bridge" / "bridge.config.json"


def _parse_bool(value: Any, default: bool) -> bool:
    """Parse boolean values from config files or environment strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _parse_int(value: Any, default: int, minimum: int = 1) -> int:
    """Parse positive integers with fallback."""
    try:
        parsed = int(value)
        return parsed if parsed >= minimum else default
    except (TypeError, ValueError):
        return default


def _parse_relay_chain(value: Any) -> tuple[str, ...]:
    """Parse relay chain from a comma-separated string or list."""
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        return tuple(items) if items else DEFAULT_RELAY_CHAIN
    if isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value if str(part).strip()]
        return tuple(items) if items else DEFAULT_RELAY_CHAIN
    return DEFAULT_RELAY_CHAIN


@dataclass(frozen=True)
class CustomEngineConfig:
    """Definition for a user-configured external CLI engine."""

    name: str
    executables: tuple[str, ...]
    args: tuple[str, ...] = ()
    timeout_sec: int = CODING_CLI_TIMEOUT_SEC
    model: str = ""


@dataclass(frozen=True)
class BridgeConfig:
    """Resolved runtime configuration for local-cli-bridge."""

    doubao_model: str = DEFAULT_DOUBAO_MODEL
    doubao_scan_effort: str = DEFAULT_DOUBAO_SCAN_EFFORT
    doubao_code_model: str = DEFAULT_DOUBAO_CODE_MODEL
    doubao_code_effort: str = DEFAULT_DOUBAO_CODE_EFFORT
    doubao_code_permission_mode: str = DEFAULT_DOUBAO_CODE_PERMISSION_MODE
    qoder_model: str = DEFAULT_QODER_MODEL
    qoder_hard_model: str = DEFAULT_QODER_HARD_MODEL
    qoder_hard_effort: str = DEFAULT_QODER_HARD_EFFORT
    workbuddy_model: str = DEFAULT_WORKBUDDY_MODEL
    workbuddy_fallback_model: str = DEFAULT_WORKBUDDY_FALLBACK_MODEL
    workbuddy_permission_mode: str = DEFAULT_WORKBUDDY_PERMISSION_MODE
    workbuddy_hard_model: str = DEFAULT_WORKBUDDY_HARD_MODEL
    workbuddy_hard_effort: str = DEFAULT_WORKBUDDY_HARD_EFFORT
    workbuddy_no_session_persistence: bool = True
    gemini_api_key: str = ""
    gemini_fallback_model: str = DEFAULT_GEMINI_FALLBACK_MODEL
    local_llm_base_url: str = DEFAULT_LOCAL_LLM_BASE_URL
    local_llm_model: str = DEFAULT_LOCAL_LLM_MODEL
    local_llm_scan_model: str = DEFAULT_LOCAL_LLM_SCAN_MODEL
    local_llm_api_key: str = ""
    local_llm_timeout_sec: int = DEFAULT_LOCAL_LLM_TIMEOUT_SEC
    scan_engine: str = DEFAULT_SCAN_ENGINE
    relay_chain: tuple[str, ...] = DEFAULT_RELAY_CHAIN
    relay_enabled: bool = True
    auto_hook_enabled: bool = True
    handoff_path: str = DEFAULT_HANDOFF_REL_PATH
    stats_path: Path = field(default_factory=default_stats_path)
    quota_path: Path = field(default_factory=default_quota_path)
    doubao_timeout_sec: int = DOUBAO_TIMEOUT_SEC
    coding_cli_timeout_sec: int = CODING_CLI_TIMEOUT_SEC
    gemini_api_timeout_sec: int = GEMINI_API_TIMEOUT_SEC
    health_probe_timeout_sec: int = HEALTH_PROBE_TIMEOUT_SEC
    mcp_soft_wait_sec: int = DEFAULT_MCP_SOFT_WAIT_SEC
    json_output_mode: bool = True
    credit_multipliers: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CREDIT_MULTIPLIERS)
    )
    custom_engines: dict[str, CustomEngineConfig] = field(default_factory=dict)
    config_source: str = "builtin_defaults"
    paused: bool = False


def candidate_cli_dirs(platform_name: str | None = None) -> list[Path]:
    """Return common user-level CLI directories for Windows or POSIX platforms."""
    target_os = platform_name or os.name
    home = Path.home()

    if target_os == "nt":
        user_profile = Path(os.environ.get("USERPROFILE", str(home)))
        appdata = Path(os.environ.get("APPDATA", str(user_profile / "AppData" / "Roaming")))
        localappdata = Path(os.environ.get("LOCALAPPDATA", str(user_profile / "AppData" / "Local")))
        return [
            appdata / "npm",
            user_profile / ".local" / "bin",
            user_profile / ".qoder-cn" / "bin" / "qoderclicn",
            user_profile / ".qoder-cn" / "bin",
            user_profile / ".qoder-cn" / "entry",
            user_profile / ".qoder" / "bin" / "qodercli",
            user_profile / ".qoder" / "bin",
            user_profile / ".qoder" / "entry",
            localappdata / "Programs" / "Qoder",
        ]

    return [
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".npm-global" / "bin",
        home / ".local" / "bin",
        home / ".qoder-cn" / "bin",
        home / ".qoder" / "bin",
        home / ".nvm" / "current" / "bin",
    ]


def resolve_cli(names: list[str], extra_dirs: list[Path] | None = None) -> str | None:
    """Resolve a CLI executable path across PATH and standard install directories."""
    exts = [".exe", ".cmd", ".bat", ""] if os.name == "nt" else [""]
    for name in names:
        for ext in exts:
            candidate = name if (ext and name.lower().endswith(ext)) else f"{name}{ext}"
            found = shutil.which(candidate)
            if found:
                return found

    search_dirs: list[Path] = []
    if extra_dirs:
        search_dirs.extend(extra_dirs)
    search_dirs.extend(candidate_cli_dirs())

    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for name in names:
            for ext in exts:
                target = directory / (name if (ext and name.lower().endswith(ext)) else f"{name}{ext}")
                if target.is_file():
                    return str(target)
    return None


def is_api_key_configured(raw_key: str | None) -> bool:
    """Check whether GEMINI_API_KEY is populated with a non-placeholder ASCII value."""
    if not raw_key:
        return False
    val = raw_key.strip()
    if not val:
        return False
    lowered = val.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return False
    if any(ord(ch) > 127 for ch in val):
        return False
    return len(val) >= 16


def _parse_credit_multipliers(raw_multipliers: Any) -> dict[str, float]:
    """Merge user-configured reference credit multipliers onto built-in defaults."""
    merged = dict(DEFAULT_CREDIT_MULTIPLIERS)
    if not isinstance(raw_multipliers, dict):
        return merged
    for key, val in raw_multipliers.items():
        if not isinstance(key, str) or not key.strip() or isinstance(val, bool):
            continue
        try:
            merged[key.strip()] = float(val)
        except (TypeError, ValueError):
            continue
    return merged


def _parse_custom_engines(raw_engines: Any) -> dict[str, CustomEngineConfig]:
    """Parse custom CLI engine definitions from JSON configuration."""
    if not isinstance(raw_engines, dict):
        return {}
    parsed: dict[str, CustomEngineConfig] = {}
    for name, spec in raw_engines.items():
        if not isinstance(name, str) or not isinstance(spec, dict):
            continue
        executables_raw = spec.get("executables")
        if not isinstance(executables_raw, list):
            continue
        executables = tuple(str(item).strip() for item in executables_raw if str(item).strip())
        if not executables:
            continue
        args_raw = spec.get("args", [])
        args = (
            tuple(str(item) for item in args_raw)
            if isinstance(args_raw, list)
            else ()
        )
        parsed[name.strip()] = CustomEngineConfig(
            name=name.strip(),
            executables=executables,
            args=args,
            timeout_sec=_parse_int(spec.get("timeout_sec"), CODING_CLI_TIMEOUT_SEC),
            model=str(spec.get("model", "")).strip(),
        )
    return parsed


def _find_config_file(workspace: Path | None) -> Path | None:
    """Locate the highest-priority configuration file if any exists."""
    candidates: list[Path] = []
    env_path = os.environ.get("BRIDGE_CONFIG_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    if workspace is not None:
        candidates.append(workspace / "bridge.config.json")
    candidates.append(Path.home() / ".local-cli-bridge" / "bridge.config.json")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_config(workspace: Path | None = None) -> BridgeConfig:
    """Load configuration with precedence: env vars > config file > built-in defaults."""
    file_data: dict[str, Any] = {}
    config_source = "builtin_defaults"

    config_file = _find_config_file(workspace)
    if config_file is not None:
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_data = loaded
                config_source = str(config_file)
        except (OSError, json.JSONDecodeError):
            config_source = f"invalid_config_fallback:{config_file}"

    # Global fallback: when a non-default config file (e.g. <workspace>/bridge.config.json)
    # omits the relay switches, honor the user's global default config instead.
    relay_enabled_raw: Any = file_data.get("relay_enabled")
    auto_hook_enabled_raw: Any = file_data.get("auto_hook_enabled")
    if config_file is not None and config_file != default_config_path():
        if "relay_enabled" not in file_data or "auto_hook_enabled" not in file_data:
            global_data = _read_json_dict(default_config_path())
            if "relay_enabled" not in file_data:
                relay_enabled_raw = global_data.get("relay_enabled")
            if "auto_hook_enabled" not in file_data:
                auto_hook_enabled_raw = global_data.get("auto_hook_enabled")

    doubao_model = os.environ.get(
        "DOUBAO_MODEL", str(file_data.get("doubao_model", DEFAULT_DOUBAO_MODEL))
    ).strip() or DEFAULT_DOUBAO_MODEL
    doubao_scan_effort = os.environ.get(
        "DOUBAO_SCAN_EFFORT", str(file_data.get("doubao_scan_effort", DEFAULT_DOUBAO_SCAN_EFFORT))
    ).strip() or DEFAULT_DOUBAO_SCAN_EFFORT
    doubao_code_model = os.environ.get(
        "DOUBAO_CODE_MODEL", str(file_data.get("doubao_code_model", doubao_model))
    ).strip() or DEFAULT_DOUBAO_CODE_MODEL
    doubao_code_effort = os.environ.get(
        "DOUBAO_CODE_EFFORT", str(file_data.get("doubao_code_effort", DEFAULT_DOUBAO_CODE_EFFORT))
    ).strip() or DEFAULT_DOUBAO_CODE_EFFORT
    doubao_code_perm = os.environ.get(
        "DOUBAO_CODE_PERMISSION_MODE",
        str(file_data.get("doubao_code_permission_mode", DEFAULT_DOUBAO_CODE_PERMISSION_MODE)),
    ).strip() or DEFAULT_DOUBAO_CODE_PERMISSION_MODE
    qoder_model = os.environ.get(
        "QODER_MODEL", str(file_data.get("qoder_model", DEFAULT_QODER_MODEL))
    ).strip() or DEFAULT_QODER_MODEL
    qoder_hard_model = os.environ.get(
        "QODER_HARD_MODEL",
        str(file_data.get("qoder_hard_model", DEFAULT_QODER_HARD_MODEL)),
    ).strip()
    qoder_hard_effort = os.environ.get(
        "QODER_HARD_EFFORT",
        str(file_data.get("qoder_hard_effort", DEFAULT_QODER_HARD_EFFORT)),
    ).strip() or DEFAULT_QODER_HARD_EFFORT
    workbuddy_model = os.environ.get(
        "WORKBUDDY_MODEL", str(file_data.get("workbuddy_model", DEFAULT_WORKBUDDY_MODEL))
    ).strip() or DEFAULT_WORKBUDDY_MODEL
    if "WORKBUDDY_FALLBACK_MODEL" in os.environ:
        workbuddy_fallback_model = os.environ["WORKBUDDY_FALLBACK_MODEL"].strip()
    elif "workbuddy_fallback_model" in file_data:
        workbuddy_fallback_model = str(file_data["workbuddy_fallback_model"] or "").strip()
    else:
        workbuddy_fallback_model = DEFAULT_WORKBUDDY_FALLBACK_MODEL
    workbuddy_perm = os.environ.get(
        "WORKBUDDY_PERMISSION_MODE",
        str(file_data.get("workbuddy_permission_mode", DEFAULT_WORKBUDDY_PERMISSION_MODE)),
    ).strip() or DEFAULT_WORKBUDDY_PERMISSION_MODE
    workbuddy_hard_model = os.environ.get(
        "WORKBUDDY_HARD_MODEL",
        str(file_data.get("workbuddy_hard_model", DEFAULT_WORKBUDDY_HARD_MODEL)),
    ).strip()
    workbuddy_hard_effort = os.environ.get(
        "WORKBUDDY_HARD_EFFORT",
        str(file_data.get("workbuddy_hard_effort", DEFAULT_WORKBUDDY_HARD_EFFORT)),
    ).strip() or DEFAULT_WORKBUDDY_HARD_EFFORT

    workbuddy_no_persist = _parse_bool(
        os.environ.get(
            "WORKBUDDY_NO_SESSION_PERSISTENCE",
            file_data.get("workbuddy_no_session_persistence", True),
        ),
        True,
    )

    gemini_api_key = os.environ.get(
        "GEMINI_API_KEY", str(file_data.get("gemini_api_key", ""))
    ).strip()
    gemini_fallback_model = os.environ.get(
        "GEMINI_FALLBACK_MODEL",
        str(file_data.get("gemini_fallback_model", DEFAULT_GEMINI_FALLBACK_MODEL)),
    ).strip() or DEFAULT_GEMINI_FALLBACK_MODEL

    local_llm_base_url = os.environ.get(
        "LOCAL_LLM_BASE_URL",
        str(file_data.get("local_llm_base_url", DEFAULT_LOCAL_LLM_BASE_URL)),
    ).strip() or DEFAULT_LOCAL_LLM_BASE_URL
    local_llm_model = os.environ.get(
        "LOCAL_LLM_MODEL",
        str(file_data.get("local_llm_model", DEFAULT_LOCAL_LLM_MODEL)),
    ).strip()
    local_llm_scan_model = os.environ.get(
        "LOCAL_LLM_SCAN_MODEL",
        str(file_data.get("local_llm_scan_model", DEFAULT_LOCAL_LLM_SCAN_MODEL)),
    ).strip()
    local_llm_api_key = os.environ.get(
        "LOCAL_LLM_API_KEY",
        str(file_data.get("local_llm_api_key", "")),
    ).strip()
    local_llm_timeout = _parse_int(
        os.environ.get("LOCAL_LLM_TIMEOUT_SEC", file_data.get("local_llm_timeout_sec")),
        DEFAULT_LOCAL_LLM_TIMEOUT_SEC,
        minimum=5,
    )

    scan_engine = os.environ.get(
        "BRIDGE_SCAN_ENGINE",
        str(file_data.get("scan_engine", DEFAULT_SCAN_ENGINE)),
    ).strip() or DEFAULT_SCAN_ENGINE

    env_relay = os.environ.get("BRIDGE_RELAY_CHAIN", "").strip()
    relay_raw = env_relay if env_relay else file_data.get("relay_chain", DEFAULT_RELAY_CHAIN)
    relay_chain = _parse_relay_chain(relay_raw)

    handoff_path = os.environ.get(
        "BRIDGE_HANDOFF_PATH",
        str(file_data.get("handoff_path", DEFAULT_HANDOFF_REL_PATH)),
    ).strip() or DEFAULT_HANDOFF_REL_PATH

    raw_stats = os.environ.get(
        "BRIDGE_STATS_PATH", str(file_data.get("stats_path", ""))
    ).strip()
    stats_path = Path(raw_stats).expanduser() if raw_stats else default_stats_path()

    raw_quota = os.environ.get(
        "BRIDGE_QUOTA_PATH", str(file_data.get("quota_path", ""))
    ).strip()
    quota_path = Path(raw_quota).expanduser() if raw_quota else default_quota_path()

    doubao_timeout = _parse_int(
        os.environ.get("DOUBAO_TIMEOUT_SEC", file_data.get("doubao_timeout_sec")),
        DOUBAO_TIMEOUT_SEC,
    )
    coding_timeout = _parse_int(
        os.environ.get("CODING_CLI_TIMEOUT_SEC", file_data.get("coding_cli_timeout_sec")),
        CODING_CLI_TIMEOUT_SEC,
    )
    gemini_timeout = _parse_int(
        os.environ.get("GEMINI_API_TIMEOUT_SEC", file_data.get("gemini_api_timeout_sec")),
        GEMINI_API_TIMEOUT_SEC,
    )
    probe_timeout = _parse_int(
        os.environ.get("HEALTH_PROBE_TIMEOUT_SEC", file_data.get("health_probe_timeout_sec")),
        HEALTH_PROBE_TIMEOUT_SEC,
    )
    raw_soft_wait = _parse_int(
        os.environ.get("BRIDGE_MCP_SOFT_WAIT_SEC", file_data.get("mcp_soft_wait_sec")),
        DEFAULT_MCP_SOFT_WAIT_SEC,
        minimum=5,
    )
    mcp_soft_wait = min(MAX_MCP_SOFT_WAIT_SEC, max(5, raw_soft_wait))

    json_output_mode = _parse_bool(
        os.environ.get("BRIDGE_JSON_OUTPUT", file_data.get("json_output_mode", True)),
        True,
    )
    paused_env = os.environ.get("BRIDGE_PAUSED", "").strip()
    relay_env = os.environ.get("BRIDGE_RELAY_ENABLED", "").strip()
    disabled_raw = os.environ.get("BRIDGE_DISABLED", "").strip()
    if paused_env:
        paused = _parse_bool(paused_env, False)
        relay_enabled = not paused
    elif relay_env:
        relay_enabled = _parse_bool(relay_env, True)
        paused = not relay_enabled
    elif disabled_raw:
        paused = _parse_bool(disabled_raw, False)
        relay_enabled = not paused
    else:
        file_paused = file_data.get("paused")
        file_relay = relay_enabled_raw
        if isinstance(file_paused, bool) and file_relay is None:
            paused = file_paused
            relay_enabled = not paused
        elif file_relay is not None and not isinstance(file_paused, bool):
            relay_enabled = _parse_bool(file_relay, True)
            paused = not relay_enabled
        elif isinstance(file_paused, bool) and file_relay is not None:
            paused = file_paused or not _parse_bool(file_relay, True)
            relay_enabled = not paused
        else:
            paused = False
            relay_enabled = True

    credit_multipliers = _parse_credit_multipliers(file_data.get("credit_multipliers"))
    custom_engines = _parse_custom_engines(file_data.get("custom_engines"))

    disable_hook_env = os.environ.get("BRIDGE_DISABLE_AUTO_HOOK", "").strip()
    auto_hook_env = os.environ.get("BRIDGE_AUTO_HOOK_ENABLED", "").strip()
    if disable_hook_env:
        auto_hook_enabled = not _parse_bool(disable_hook_env, False)
    elif auto_hook_env:
        auto_hook_enabled = _parse_bool(auto_hook_env, True)
    else:
        auto_hook_enabled = _parse_bool(auto_hook_enabled_raw, True)

    return BridgeConfig(
        doubao_model=doubao_model,
        doubao_scan_effort=doubao_scan_effort,
        doubao_code_model=doubao_code_model,
        doubao_code_effort=doubao_code_effort,
        doubao_code_permission_mode=doubao_code_perm,
        qoder_model=qoder_model,
        qoder_hard_model=qoder_hard_model,
        qoder_hard_effort=qoder_hard_effort,
        workbuddy_model=workbuddy_model,
        workbuddy_fallback_model=workbuddy_fallback_model,
        workbuddy_permission_mode=workbuddy_perm,
        workbuddy_hard_model=workbuddy_hard_model,
        workbuddy_hard_effort=workbuddy_hard_effort,
        workbuddy_no_session_persistence=workbuddy_no_persist,
        gemini_api_key=gemini_api_key,
        gemini_fallback_model=gemini_fallback_model,
        local_llm_base_url=local_llm_base_url,
        local_llm_model=local_llm_model,
        local_llm_scan_model=local_llm_scan_model,
        local_llm_api_key=local_llm_api_key,
        local_llm_timeout_sec=local_llm_timeout,
        scan_engine=scan_engine,
        relay_chain=relay_chain,
        relay_enabled=relay_enabled,
        auto_hook_enabled=auto_hook_enabled,
        handoff_path=handoff_path,
        stats_path=stats_path,
        quota_path=quota_path,
        doubao_timeout_sec=doubao_timeout,
        coding_cli_timeout_sec=coding_timeout,
        gemini_api_timeout_sec=gemini_timeout,
        health_probe_timeout_sec=probe_timeout,
        mcp_soft_wait_sec=mcp_soft_wait,
        json_output_mode=json_output_mode,
        credit_multipliers=credit_multipliers,
        custom_engines=custom_engines,
        config_source=config_source,
        paused=paused,
    )


_EDITABLE_BOOL_CONFIG_KEYS = frozenset({"paused", "relay_enabled", "auto_hook_enabled"})
_EDITABLE_STR_CONFIG_KEYS = frozenset(
    {
        "scan_engine",
        "doubao_model",
        "doubao_scan_effort",
        "doubao_code_model",
        "doubao_code_effort",
        "workbuddy_model",
        "workbuddy_fallback_model",
        "workbuddy_permission_mode",
        "qoder_model",
        "qoder_hard_model",
        "qoder_hard_effort",
        "workbuddy_hard_model",
        "workbuddy_hard_effort",
        "gemini_fallback_model",
        "local_llm_base_url",
        "local_llm_model",
        "local_llm_scan_model",
        "local_llm_api_key",
    }
)
_ALLOW_EMPTY_STR_CONFIG_KEYS = frozenset(
    {
        "local_llm_model",
        "local_llm_scan_model",
        "qoder_hard_model",
        "workbuddy_hard_model",
        "workbuddy_fallback_model",
    }
)


def _write_json_atomic(config_file: Path, payload: dict[str, Any]) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{config_file.name}.", suffix=".tmp", dir=str(config_file.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, config_file)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_dict(config_file: Path) -> dict[str, Any]:
    if not config_file.is_file():
        return {}
    try:
        loaded = json.loads(config_file.read_text(encoding="utf-8"))
        return dict(loaded) if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_user_config_updates(
    updates: dict[str, Any],
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Persist editable routing and model preferences atomically into user bridge.config.json."""
    config_file = target_path or default_config_path()
    existing = _read_json_dict(config_file)

    if isinstance(updates, dict):
        for key in _EDITABLE_STR_CONFIG_KEYS:
            if key in updates and isinstance(updates[key], str):
                cleaned = updates[key].strip()
                if cleaned or key in _ALLOW_EMPTY_STR_CONFIG_KEYS:
                    existing[key] = cleaned

        for key in _EDITABLE_BOOL_CONFIG_KEYS:
            if key in updates and isinstance(updates[key], bool):
                existing[key] = bool(updates[key])

        if "paused" in updates and isinstance(updates["paused"], bool) and "relay_enabled" not in updates:
            existing["relay_enabled"] = not bool(updates["paused"])
        elif "relay_enabled" in updates and isinstance(updates["relay_enabled"], bool) and "paused" not in updates:
            existing["paused"] = not bool(updates["relay_enabled"])

        if "local_llm_timeout_sec" in updates and updates["local_llm_timeout_sec"] is not None:
            existing["local_llm_timeout_sec"] = _parse_int(
                updates["local_llm_timeout_sec"], DEFAULT_LOCAL_LLM_TIMEOUT_SEC, minimum=5
            )

        if "relay_chain" in updates and isinstance(updates["relay_chain"], (list, tuple)):
            cleaned_chain = [str(item).strip() for item in updates["relay_chain"] if str(item).strip()]
            if cleaned_chain:
                existing["relay_chain"] = cleaned_chain

    _write_json_atomic(config_file, existing)
    return {"config_path": str(config_file), "saved": existing}


BUILTIN_CLI_SPECS: dict[str, dict[str, Any]] = {
    "doubao_code": {
        "label": "豆包编码 Doubao Code",
        "executables": ["doubao"],
        "args": ["-C", "{workspace}", "-p", "-", "--permission-mode", "always_allow"],
        "timeout_sec": CODING_CLI_TIMEOUT_SEC,
        "model_attr": "doubao_code_model",
    },
    "workbuddy": {
        "label": "WorkBuddy (CodeBuddy)",
        "executables": ["codebuddy", "cbc"],
        "args": ["-p", "-y"],
        "timeout_sec": CODING_CLI_TIMEOUT_SEC,
        "model_attr": "workbuddy_model",
    },
    "qoder": {
        "label": "Qoder CLI",
        "executables": ["qoderclicn", "qodercn", "qodercli", "qoder"],
        "args": ["-p", "-w", "{workspace}"],
        "timeout_sec": CODING_CLI_TIMEOUT_SEC,
        "model_attr": "qoder_model",
    },
}

KNOWN_CLI_PRESETS: dict[str, dict[str, Any]] = {
    "claude_code": {
        "label": "Claude Code",
        "executables": ["claude"],
        "args": ["-p", "--model", "{model}"],
        "timeout_sec": 600,
        "model": "",
    },
    "codex": {
        "label": "OpenAI Codex CLI",
        "executables": ["codex"],
        "args": ["exec", "-C", "{workspace}", "-m", "{model}", "-"],
        "timeout_sec": 600,
        "model": "",
    },
    "gemini_cli": {
        "label": "Gemini CLI",
        "executables": ["gemini"],
        "args": ["-p", "-", "-m", "{model}"],
        "timeout_sec": 300,
        "model": "",
    },
    "opencode": {
        "label": "OpenCode CLI",
        "executables": ["opencode"],
        "args": ["run", "-m", "{model}"],
        "timeout_sec": 600,
        "model": "",
    },
    "aider": {
        "label": "Aider",
        "executables": ["aider"],
        "args": ["--yes-always", "--message-file", "-"],
        "timeout_sec": 600,
        "model": "",
    },
    "kimi": {
        "label": "Kimi CLI",
        "executables": ["kimi"],
        "args": ["-p", "-"],
        "timeout_sec": 600,
        "model": "",
    },
}

_RESERVED_ENGINE_IDS = frozenset({"doubao", "doubao_code", "workbuddy", "qoder", "local_llm", "gemini_api"})
_ENGINE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")


def discover_installed_clis(cfg: BridgeConfig) -> list[dict[str, Any]]:
    """Discover built-in, preset, and user-configured coding CLIs on the host machine."""
    results: list[dict[str, Any]] = []
    relay_set = set(cfg.relay_chain)

    for eng_id, spec in BUILTIN_CLI_SPECS.items():
        path = resolve_cli(list(spec["executables"]))
        results.append(
            {
                "id": eng_id,
                "label": spec["label"],
                "kind": "builtin",
                "executables": list(spec["executables"]),
                "args": list(spec["args"]),
                "model": str(getattr(cfg, spec["model_attr"], "")),
                "timeout_sec": int(spec["timeout_sec"]),
                "available": bool(path),
                "path": path,
                "in_relay_chain": eng_id in relay_set,
                "is_scan_engine": cfg.scan_engine == eng_id or (eng_id == "doubao_code" and cfg.scan_engine == "doubao"),
                "configured": True,
            }
        )

    for eng_id, spec in cfg.custom_engines.items():
        path = resolve_cli(list(spec.executables))
        preset_meta = KNOWN_CLI_PRESETS.get(eng_id)
        results.append(
            {
                "id": eng_id,
                "label": str(preset_meta["label"]) if preset_meta else eng_id,
                "kind": "custom",
                "executables": list(spec.executables),
                "args": list(spec.args),
                "model": spec.model,
                "timeout_sec": spec.timeout_sec,
                "available": bool(path),
                "path": path,
                "in_relay_chain": eng_id in relay_set,
                "is_scan_engine": cfg.scan_engine == eng_id,
                "configured": True,
            }
        )

    for eng_id, preset in KNOWN_CLI_PRESETS.items():
        if eng_id in cfg.custom_engines:
            continue
        path = resolve_cli(list(preset["executables"]))
        results.append(
            {
                "id": eng_id,
                "label": preset["label"],
                "kind": "preset",
                "executables": list(preset["executables"]),
                "args": list(preset["args"]),
                "model": preset["model"],
                "timeout_sec": int(preset["timeout_sec"]),
                "available": bool(path),
                "path": path,
                "in_relay_chain": eng_id in relay_set,
                "is_scan_engine": cfg.scan_engine == eng_id,
                "configured": False,
            }
        )

    return results


def upsert_custom_engine(
    name: str,
    executables: list[str],
    args: list[str] | None = None,
    model: str = "",
    timeout_sec: int = CODING_CLI_TIMEOUT_SEC,
    add_to_relay: bool = True,
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Create or update a custom CLI engine in user bridge.config.json."""
    cleaned_name = (name or "").strip()
    if not _ENGINE_ID_PATTERN.match(cleaned_name):
        raise ValueError("引擎 ID 仅支持 1~32 位字母、数字、下划线或短横线，且需以字母或数字开头")
    if cleaned_name in _RESERVED_ENGINE_IDS:
        raise ValueError(f"`{cleaned_name}` 为内置保留引擎名称，请使用其他自定义 ID")

    cleaned_exes = [str(item).strip() for item in (executables or []) if str(item).strip()]
    if not cleaned_exes:
        raise ValueError("至少需要提供一个可执行命令名称或路径")

    cleaned_args = [str(item) for item in (args or []) if str(item).strip()]
    safe_timeout = _parse_int(timeout_sec, CODING_CLI_TIMEOUT_SEC)

    config_file = target_path or default_config_path()
    existing = _read_json_dict(config_file)

    custom_map = existing.get("custom_engines")
    if not isinstance(custom_map, dict):
        custom_map = {}
    else:
        custom_map = dict(custom_map)

    custom_map[cleaned_name] = {
        "executables": cleaned_exes,
        "args": cleaned_args,
        "timeout_sec": safe_timeout,
        "model": (model or "").strip(),
    }
    existing["custom_engines"] = custom_map

    if add_to_relay:
        raw_chain = existing.get("relay_chain")
        if isinstance(raw_chain, list) and raw_chain:
            chain = [str(x).strip() for x in raw_chain if str(x).strip()]
        else:
            chain = list(DEFAULT_RELAY_CHAIN)
        if cleaned_name not in chain:
            if "gemini_api" in chain:
                chain.insert(chain.index("gemini_api"), cleaned_name)
            else:
                chain.append(cleaned_name)
        existing["relay_chain"] = chain

    _write_json_atomic(config_file, existing)
    return {"config_path": str(config_file), "engine": cleaned_name, "saved": existing}


def delete_custom_engine(
    name: str,
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Remove a custom CLI engine and clean it from relay_chain / scan_engine."""
    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise ValueError("引擎名称不能为空")

    config_file = target_path or default_config_path()
    existing = _read_json_dict(config_file)

    custom_map = existing.get("custom_engines")
    if isinstance(custom_map, dict) and cleaned_name in custom_map:
        updated_map = dict(custom_map)
        del updated_map[cleaned_name]
        existing["custom_engines"] = updated_map

    raw_chain = existing.get("relay_chain")
    if isinstance(raw_chain, list):
        filtered = [str(x).strip() for x in raw_chain if str(x).strip() and str(x).strip() != cleaned_name]
        if filtered:
            existing["relay_chain"] = filtered

    if str(existing.get("scan_engine", "")).strip() == cleaned_name:
        existing["scan_engine"] = DEFAULT_SCAN_ENGINE

    _write_json_atomic(config_file, existing)
    return {"config_path": str(config_file), "removed": cleaned_name, "saved": existing}
