"""Configuration loading, cross-platform CLI discovery, and API key checks."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
from typing import Any

from .quota import default_quota_path

MAX_OUTPUT_CHARS = 16000
DOUBAO_TIMEOUT_SEC = 300
CODING_CLI_TIMEOUT_SEC = 600
GEMINI_API_TIMEOUT_SEC = 120
HEALTH_PROBE_TIMEOUT_SEC = 10

DEFAULT_DOUBAO_MODEL = "person-deepseek-v4-1-flash-261017"
DEFAULT_DOUBAO_SCAN_EFFORT = "medium"
DEFAULT_DOUBAO_CODE_MODEL = "person-deepseek-v4-1-flash-261017"
DEFAULT_DOUBAO_CODE_EFFORT = "max"
DEFAULT_DOUBAO_CODE_PERMISSION_MODE = "always_allow"
DEFAULT_QODER_MODEL = "MiniMax-M4"
DEFAULT_WORKBUDDY_MODEL = "glm-5.3-flash"
DEFAULT_WORKBUDDY_PERMISSION_MODE = "acceptEdits"
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-4-hydrogen"
DEFAULT_SCAN_ENGINE = "doubao"
DEFAULT_RELAY_CHAIN: tuple[str, ...] = ("doubao_code", "workbuddy", "qoder", "gemini_api")
DEFAULT_HANDOFF_REL_PATH = "HANDOFF.md"
DEFAULT_CREDIT_MULTIPLIERS: dict[str, float] = {
    "doubao": 0.01,
    "doubao_code": 0.05,
    "person-deepseek-v4-1-flash-261017": 0.01,
    "qoder": 0.16,
    "MiniMax-M4": 0.16,
    "workbuddy": 0.1,
    "glm-5.3-flash": 0.08,
    "glm-5.3": 0.25,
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
    workbuddy_model: str = DEFAULT_WORKBUDDY_MODEL
    workbuddy_permission_mode: str = DEFAULT_WORKBUDDY_PERMISSION_MODE
    workbuddy_no_session_persistence: bool = True
    gemini_api_key: str = ""
    gemini_fallback_model: str = DEFAULT_GEMINI_FALLBACK_MODEL
    scan_engine: str = DEFAULT_SCAN_ENGINE
    relay_chain: tuple[str, ...] = DEFAULT_RELAY_CHAIN
    handoff_path: str = DEFAULT_HANDOFF_REL_PATH
    stats_path: Path = field(default_factory=default_stats_path)
    quota_path: Path = field(default_factory=default_quota_path)
    doubao_timeout_sec: int = DOUBAO_TIMEOUT_SEC
    coding_cli_timeout_sec: int = CODING_CLI_TIMEOUT_SEC
    gemini_api_timeout_sec: int = GEMINI_API_TIMEOUT_SEC
    health_probe_timeout_sec: int = HEALTH_PROBE_TIMEOUT_SEC
    json_output_mode: bool = True
    credit_multipliers: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CREDIT_MULTIPLIERS)
    )
    custom_engines: dict[str, CustomEngineConfig] = field(default_factory=dict)
    config_source: str = "builtin_defaults"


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
    workbuddy_model = os.environ.get(
        "WORKBUDDY_MODEL", str(file_data.get("workbuddy_model", DEFAULT_WORKBUDDY_MODEL))
    ).strip() or DEFAULT_WORKBUDDY_MODEL
    workbuddy_perm = os.environ.get(
        "WORKBUDDY_PERMISSION_MODE",
        str(file_data.get("workbuddy_permission_mode", DEFAULT_WORKBUDDY_PERMISSION_MODE)),
    ).strip() or DEFAULT_WORKBUDDY_PERMISSION_MODE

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

    json_output_mode = _parse_bool(
        os.environ.get("BRIDGE_JSON_OUTPUT", file_data.get("json_output_mode", True)),
        True,
    )
    credit_multipliers = _parse_credit_multipliers(file_data.get("credit_multipliers"))
    custom_engines = _parse_custom_engines(file_data.get("custom_engines"))

    return BridgeConfig(
        doubao_model=doubao_model,
        doubao_scan_effort=doubao_scan_effort,
        doubao_code_model=doubao_code_model,
        doubao_code_effort=doubao_code_effort,
        doubao_code_permission_mode=doubao_code_perm,
        qoder_model=qoder_model,
        workbuddy_model=workbuddy_model,
        workbuddy_permission_mode=workbuddy_perm,
        workbuddy_no_session_persistence=workbuddy_no_persist,
        gemini_api_key=gemini_api_key,
        gemini_fallback_model=gemini_fallback_model,
        scan_engine=scan_engine,
        relay_chain=relay_chain,
        handoff_path=handoff_path,
        stats_path=stats_path,
        quota_path=quota_path,
        doubao_timeout_sec=doubao_timeout,
        coding_cli_timeout_sec=coding_timeout,
        gemini_api_timeout_sec=gemini_timeout,
        health_probe_timeout_sec=probe_timeout,
        json_output_mode=json_output_mode,
        credit_multipliers=credit_multipliers,
        custom_engines=custom_engines,
        config_source=config_source,
    )
