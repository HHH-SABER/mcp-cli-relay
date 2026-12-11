"""Unit tests for atomic HANDOFF.md updates, anchor migration, and path guards."""

from __future__ import annotations

from pathlib import Path
import pytest

from local_cli_bridge.handoff import (
    extract_candidate_files_from_handoff,
    resolve_handoff_path,
    update_handoff_section,
)


def test_update_handoff_creates_anchored_template_and_preserves_other_modules(tmp_path: Path) -> None:
    path1 = update_handoff_section(tmp_path, 1, "文件 `src/app.py:10-20` 核心路由。")
    assert path1 == (tmp_path / "HANDOFF.md").resolve()

    path2 = update_handoff_section(tmp_path, 3, "Qoder 完成修改并自测通过。")
    assert path2 == path1

    text = path1.read_text(encoding="utf-8")
    assert "<!-- BRIDGE_MODULE_1_START -->" in text
    assert "文件 `src/app.py:10-20` 核心路由。" in text
    assert "Qoder 完成修改并自测通过。" in text
    assert "待 Antigravity 主大脑写入" in text or "待" in text


def test_update_handoff_append_mode(tmp_path: Path) -> None:
    update_handoff_section(tmp_path, 1, "第一次扫描结果", append=False)
    update_handoff_section(tmp_path, 1, "第二次补充扫描", append=True)

    text = (tmp_path / "HANDOFF.md").read_text(encoding="utf-8")
    assert "第一次扫描结果" in text
    assert "第二次补充扫描" in text
    assert "---" in text


def test_update_handoff_legacy_format_does_not_clobber_custom_trailing_section(tmp_path: Path) -> None:
    legacy = (
        "# 项目协作交接单 (HANDOFF.md)\n\n"
        "## 【模块一：前端初筛摘要】\n"
        "旧扫描内容\n\n"
        "## 【模块二：架构规划与原子清单】\n"
        "旧规划内容\n\n"
        "## 【模块三：施工结果与自测日志】\n"
        "旧施工内容\n\n"
        "## 备注\n"
        "这一段人工备注绝不能被模块三覆盖。\n"
    )
    handoff = tmp_path / "HANDOFF.md"
    handoff.write_text(legacy, encoding="utf-8")

    update_handoff_section(tmp_path, 3, "新的施工日志")
    updated = handoff.read_text(encoding="utf-8")

    assert "新的施工日志" in updated
    assert "旧施工内容" not in updated
    assert "## 备注" in updated
    assert "这一段人工备注绝不能被模块三覆盖。" in updated


def test_resolve_handoff_path_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        resolve_handoff_path(tmp_path, "../outside.md")

    outside = tmp_path.parent / "outside_abs.md"
    with pytest.raises(ValueError):
        resolve_handoff_path(tmp_path, str(outside))

    inside = resolve_handoff_path(tmp_path, ".bridge/HANDOFF.md")
    assert inside == (tmp_path / ".bridge" / "HANDOFF.md").resolve()


def test_extract_candidate_files_from_handoff(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    a = src_dir / "a.py"
    b = src_dir / "b.py"
    a.write_text("print('a')", encoding="utf-8")
    b.write_text("print('b')", encoding="utf-8")

    update_handoff_section(
        tmp_path,
        1,
        "重点文件：`src/a.py:1-10`、`src/b.py:5`、`src/missing.py:1`、`../escape.py`",
    )
    found = extract_candidate_files_from_handoff(tmp_path, max_files=3)
    assert found == [a.resolve(), b.resolve()]
