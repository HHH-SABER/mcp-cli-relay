"""Atomic HANDOFF.md management with HTML comment anchors and safe path validation."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import tempfile

HANDOFF_SECTIONS = (
    "## 【模块一：前端初筛摘要】",
    "## 【模块二：架构规划与原子清单】",
    "## 【模块三：施工结果与自测日志】",
)

_MODULE_ANCHORS = (
    ("<!-- BRIDGE_MODULE_1_START -->", "<!-- BRIDGE_MODULE_1_END -->"),
    ("<!-- BRIDGE_MODULE_2_START -->", "<!-- BRIDGE_MODULE_2_END -->"),
    ("<!-- BRIDGE_MODULE_3_START -->", "<!-- BRIDGE_MODULE_3_END -->"),
)

_PLACEHOLDER_PREFIX = "（待 "
_FILE_REF_PATTERN = re.compile(
    r"`([A-Za-z0-9_.\-/\\]+?\.[A-Za-z0-9]{1,10})(?::\d+(?:-\d+)?)?`"
)


def resolve_handoff_path(
    workspace: Path,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> Path:
    """Resolve handoff file path safely inside the workspace directory."""
    workspace_resolved = workspace.resolve()
    raw = handoff_path.strip() or default_rel.strip() or "HANDOFF.md"
    candidate = Path(raw).expanduser()
    resolved = candidate.resolve() if candidate.is_absolute() else (workspace_resolved / candidate).resolve()

    try:
        resolved.relative_to(workspace_resolved)
    except ValueError as exc:
        raise ValueError(f"交接单路径必须位于工作区目录内，已拒绝越界路径: {raw}") from exc

    return resolved


def default_handoff_template() -> str:
    """Return initial three-module HANDOFF.md template with explicit module anchors."""
    return (
        "# 项目协作交接单 (HANDOFF.md)\n\n"
        f"{HANDOFF_SECTIONS[0]}\n"
        f"{_MODULE_ANCHORS[0][0]}\n"
        "（待 `scan_with_doubao` 写入精确文件路径、行号与 300 字内逻辑摘要）\n"
        f"{_MODULE_ANCHORS[0][1]}\n\n"
        f"{HANDOFF_SECTIONS[1]}\n"
        f"{_MODULE_ANCHORS[1][0]}\n"
        "（待 Antigravity 主大脑写入修改边界、原子化执行清单与测试标准）\n"
        f"{_MODULE_ANCHORS[1][1]}\n\n"
        f"{HANDOFF_SECTIONS[2]}\n"
        f"{_MODULE_ANCHORS[2][0]}\n"
        "（待 Qoder / WorkBuddy / Gemini API 写入改动文件与自测结果）\n"
        f"{_MODULE_ANCHORS[2][1]}\n"
    )


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text to target using a same-directory temp file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _compose_module_body(existing_inner: str, new_content: str, append: bool) -> str:
    """Format module body for overwrite or append mode."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_entry = f"_更新时间: {timestamp}_\n\n{new_content.strip()}"

    cleaned_existing = existing_inner.strip()
    is_placeholder = not cleaned_existing or cleaned_existing.startswith(_PLACEHOLDER_PREFIX)
    if append and not is_placeholder:
        return f"{cleaned_existing}\n\n---\n\n{new_entry}"
    return new_entry


def update_handoff_section(
    workspace: Path,
    module_index: int,
    content: str,
    append: bool = False,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> Path:
    """Atomically update module 1, 2, or 3 in HANDOFF.md without disturbing custom sections."""
    if module_index not in (1, 2, 3):
        raise ValueError(f"无效的模块编号: {module_index}，仅支持 1 / 2 / 3")

    idx = module_index - 1
    section_header = HANDOFF_SECTIONS[idx]
    start_marker, end_marker = _MODULE_ANCHORS[idx]
    target_path = resolve_handoff_path(workspace, handoff_path=handoff_path, default_rel=default_rel)

    if target_path.is_file():
        existing = target_path.read_text(encoding="utf-8", errors="replace")
    else:
        existing = default_handoff_template()

    anchor_pattern = re.compile(
        rf"({re.escape(start_marker)}\s*\r?\n)(.*?)(\r?\n?{re.escape(end_marker)})",
        re.DOTALL,
    )
    anchor_match = anchor_pattern.search(existing)
    if anchor_match:
        body = _compose_module_body(anchor_match.group(2), content, append)
        updated = anchor_pattern.sub(
            lambda m: f"{m.group(1)}{body}\n{end_marker}",
            existing,
            count=1,
        )
        _atomic_write_text(target_path, updated)
        return target_path

    legacy_pattern = re.compile(
        rf"(^{re.escape(section_header)}\s*\r?\n)(.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    legacy_match = legacy_pattern.search(existing)
    if legacy_match:
        body = _compose_module_body(legacy_match.group(2), content, append)
        replacement = f"{section_header}\n{start_marker}\n{body}\n{end_marker}\n\n"
        updated = legacy_pattern.sub(lambda _m: replacement, existing, count=1)
    else:
        body = _compose_module_body("", content, append=False)
        suffix = f"\n\n{section_header}\n{start_marker}\n{body}\n{end_marker}\n"
        updated = existing.rstrip() + suffix

    _atomic_write_text(target_path, updated)
    return target_path


def extract_candidate_files_from_handoff(
    workspace: Path,
    max_files: int = 3,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> list[Path]:
    """Extract existing workspace file paths referenced in HANDOFF.md for fallback context."""
    try:
        target_path = resolve_handoff_path(workspace, handoff_path=handoff_path, default_rel=default_rel)
    except ValueError:
        return []

    if not target_path.is_file():
        return []

    text = target_path.read_text(encoding="utf-8", errors="replace")
    workspace_resolved = workspace.resolve()
    candidates: list[Path] = []
    seen: set[Path] = set()

    for match in _FILE_REF_PATTERN.finditer(text):
        rel_or_path = match.group(1).strip()
        if not rel_or_path:
            continue
        candidate = (workspace_resolved / rel_or_path).resolve()
        try:
            candidate.relative_to(workspace_resolved)
        except ValueError:
            continue
        if candidate == target_path.resolve() or not candidate.is_file():
            continue
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)
            if len(candidates) >= max_files:
                break

    return candidates
