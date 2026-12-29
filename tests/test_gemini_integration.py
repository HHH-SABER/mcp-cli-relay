"""Unit tests for Gemini CLI config sync, desktop handoff bundle, plan import, and CLI subcommands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from local_cli_bridge import cli
from local_cli_bridge.gemini_integration import (
    GEMINI_RULES_END,
    GEMINI_RULES_START,
    build_desktop_handoff_bundle,
    build_execution_prompt_from_plan,
    import_desktop_plan_to_handoff,
    read_handoff_section,
    sync_gemini_cli_config,
)
from local_cli_bridge.handoff import default_handoff_template, update_handoff_section


def test_sync_gemini_cli_config_creates_and_preserves_existing(tmp_path: Path) -> None:
    """首次同步创建配置文件；再次同步保留用户自定义内容并幂等更新 relay 条目。"""
    # --- 首次调用：创建 settings.json 与 GEMINI.md ---
    result = sync_gemini_cli_config(python_exe="python", gemini_dir=tmp_path)
    assert result["ok"] is True
    assert result["dry_run"] is False

    settings_path = tmp_path / "settings.json"
    rules_path = tmp_path / "GEMINI.md"
    assert settings_path.is_file()
    assert rules_path.is_file()

    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["mcpServers"]["relay"] == {
        "command": "python",
        "args": ["-m", "local_cli_bridge"],
    }

    rules_first = rules_path.read_text(encoding="utf-8")
    assert GEMINI_RULES_START in rules_first
    assert GEMINI_RULES_END in rules_first
    assert "MCP CLI Relay 多模型省额度路由规则" in rules_first

    # --- 模拟用户自定义：settings.json 加 theme 与 other 服务；GEMINI.md 加前后缀段落 ---
    settings["theme"] = "dark"
    settings["mcpServers"]["other"] = {"command": "node", "args": ["x.js"]}
    settings_path.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    prefix = "# 我的项目说明\n\n本仓库使用自研工具链，以下是全局约定。\n\n"
    suffix = "\n\n## 额外备注\n\n这段用户自定义内容绝不能被同步覆盖。\n"
    rules_path.write_text(prefix + rules_first.rstrip() + suffix, encoding="utf-8")

    # --- 再次调用：relay 更新、用户内容保留、锚点不重复堆积 ---
    result2 = sync_gemini_cli_config(python_exe="/custom/python", gemini_dir=tmp_path)
    assert result2["ok"] is True

    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark"
    assert merged["mcpServers"]["other"] == {"command": "node", "args": ["x.js"]}
    assert merged["mcpServers"]["relay"] == {
        "command": "/custom/python",
        "args": ["-m", "local_cli_bridge"],
    }

    rules_merged = rules_path.read_text(encoding="utf-8")
    assert "本仓库使用自研工具链，以下是全局约定。" in rules_merged
    assert "这段用户自定义内容绝不能被同步覆盖。" in rules_merged
    assert rules_merged.startswith(prefix)
    assert rules_merged.rstrip().endswith("这段用户自定义内容绝不能被同步覆盖。")
    assert rules_merged.count(GEMINI_RULES_START) == 1
    assert rules_merged.count(GEMINI_RULES_END) == 1
    assert "MCP CLI Relay 多模型省额度路由规则" in rules_merged


def test_sync_gemini_cli_config_invalid_json_raises(tmp_path: Path) -> None:
    """settings.json 损坏时抛 ValueError，且坏文件内容保持原样不被覆写。"""
    settings_path = tmp_path / "settings.json"
    bad_content = "{invalid"
    settings_path.write_text(bad_content, encoding="utf-8")

    with pytest.raises(ValueError, match="不是合法 JSON"):
        sync_gemini_cli_config(python_exe="python", gemini_dir=tmp_path)

    assert settings_path.read_text(encoding="utf-8") == bad_content


def test_sync_gemini_cli_config_dry_run_does_not_write(tmp_path: Path) -> None:
    """dry_run=True 时预演不落盘，但返回 settings/rules 预览。"""
    result = sync_gemini_cli_config(python_exe="python", gemini_dir=tmp_path, dry_run=True)
    assert result["ok"] is True
    assert result["dry_run"] is True

    assert not (tmp_path / "settings.json").exists()
    assert not (tmp_path / "GEMINI.md").exists()

    assert result["settings_preview"]["mcpServers"]["relay"]["command"] == "python"
    assert GEMINI_RULES_START in result["rules_preview"]
    assert GEMINI_RULES_END in result["rules_preview"]
    assert "MCP CLI Relay 多模型省额度路由规则" in result["rules_preview"]


def test_build_desktop_handoff_bundle_auto_and_explicit_files(tmp_path: Path) -> None:
    """自动提取 HANDOFF.md 引用的核心文件并截断；显式传 files 时校验越界与缺失。"""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)

    long_code = "\n".join(f"line_{i:04d} = 'payload-{i}'" for i in range(600))
    (ws / "src" / "app.py").write_text(long_code, encoding="utf-8")
    (ws / "HANDOFF.md").write_text(
        "# 项目协作交接单\n\n"
        "## 【模块一：前端初筛摘要】\n\n"
        "核心入口文件 `src/app.py`，包含主路由逻辑。\n",
        encoding="utf-8",
    )

    # --- 自动模式：从 HANDOFF.md 提取 src/app.py 并触发截断标注 ---
    result = build_desktop_handoff_bundle(ws, task="梳理架构", max_chars_per_file=200)
    assert result["handoff_found"] is True
    assert result["skipped_files"] == []
    assert [Path(p).as_posix().endswith("src/app.py") for p in result["included_files"]] == [True]
    assert "Gemini 桌面端旁路架构协作包" in result["bundle"]
    assert "梳理架构" in result["bundle"]
    assert "### 核心文件: `src/app.py`" in result["bundle"]
    assert "...（已截断，仅保留前 200 字符）..." in result["bundle"]
    assert result["chars"] == len(result["bundle"])

    # --- 显式传入越界路径：直接抛 ValueError ---
    with pytest.raises(ValueError, match="超出工作区范围"):
        build_desktop_handoff_bundle(ws, files=["../secret.txt"], task="t")

    # --- 显式传入合法文件与不存在的文件：存在的纳入，缺失的记入 skipped_files ---
    result2 = build_desktop_handoff_bundle(
        ws, files=["src/app.py", "missing.py"], task="t", max_chars_per_file=20000
    )
    assert len(result2["included_files"]) == 1
    assert Path(result2["included_files"][0]).as_posix().endswith("src/app.py")
    assert result2["skipped_files"] == ["missing.py"]
    # 显式指定且内容较短时不应触发截断标注
    assert "...（已截断" not in result2["bundle"]


def test_import_desktop_plan_to_handoff(tmp_path: Path) -> None:
    """桌面端方案写入模块二，模块一/模块三内容完整保留。"""
    update_handoff_section(tmp_path, 1, "模块一：核心文件 `src/app.py` 已完成扫描。")
    update_handoff_section(tmp_path, 3, "模块三：Qoder 施工完成，自测通过。")

    plan_text = (
        "## 架构设计\n\n将路由层抽离为独立 service，控制器只做参数校验。\n\n"
        "## 原子切片清单\n\n1. 切片A：新建 service.py；\n2. 切片B：改造 routes.py 并更新单测。\n"
    )
    target = import_desktop_plan_to_handoff(tmp_path, plan_text)
    assert target == (tmp_path / "HANDOFF.md").resolve()

    text = target.read_text(encoding="utf-8")
    assert "将路由层抽离为独立 service" in text
    assert "切片A：新建 service.py" in text
    assert "模块一：核心文件 `src/app.py` 已完成扫描。" in text
    assert "模块三：Qoder 施工完成，自测通过。" in text
    assert text.count("<!-- BRIDGE_MODULE_2_START -->") == 1
    assert text.count("<!-- BRIDGE_MODULE_2_END -->") == 1


def test_cli_subcommands_end_to_end(tmp_path: Path) -> None:
    """setup-gemini / pack-desktop / apply-plan 三个子命令端到端跑通且产物正确。"""
    gem_dir = tmp_path / "gemini"
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("def main() -> None:\n    print('hello')\n", encoding="utf-8")
    (ws / "HANDOFF.md").write_text(
        "# 项目协作交接单\n\n核心入口文件 `src/app.py`。\n", encoding="utf-8"
    )

    # --- setup-gemini：JSON 输出，写入 gem_dir ---
    rc = cli.main(["setup-gemini", "--gemini-dir", str(gem_dir), "--json"])
    assert rc == 0
    settings = json.loads((gem_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["mcpServers"]["relay"]["args"] == ["-m", "local_cli_bridge"]
    gemini_md = (gem_dir / "GEMINI.md").read_text(encoding="utf-8")
    assert GEMINI_RULES_START in gemini_md
    assert GEMINI_RULES_END in gemini_md

    # --- pack-desktop：--quiet 且 --out，bundle 写入文件 ---
    out_file = tmp_path / "bundle.md"
    rc = cli.main(
        ["pack-desktop", "--workspace", str(ws), "--task", "排查问题", "--out", str(out_file), "--quiet"]
    )
    assert rc == 0
    assert out_file.is_file()
    bundle = out_file.read_text(encoding="utf-8")
    assert "Gemini 桌面端旁路架构协作包" in bundle
    assert "排查问题" in bundle
    assert "src/app.py" in bundle

    # --- apply-plan：把规划文件写入 HANDOFF.md 模块二 ---
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "架构设计：抽离服务层。\n\n原子切片：切片1 改 models.py；切片2 改 routes.py。\n",
        encoding="utf-8",
    )
    rc = cli.main(["apply-plan", "--workspace", str(ws), "--file", str(plan_file)])
    assert rc == 0

    handoff_text = (ws / "HANDOFF.md").read_text(encoding="utf-8")
    assert "抽离服务层" in handoff_text
    assert "切片1 改 models.py" in handoff_text
    assert "<!-- BRIDGE_MODULE_2_START -->" in handoff_text
    # 原有模块引用不被破坏
    assert "`src/app.py`" in handoff_text


def test_read_handoff_section_and_build_execution_prompt(tmp_path: Path) -> None:
    """模块二为空或占位符时读不到规划；写入后剥离元信息并构造含切片与补充要求的施工提示词。"""
    # --- 无 HANDOFF.md 文件：读不到模块二，构造提示词直接抛 ValueError ---
    assert read_handoff_section(tmp_path, 2) == ""
    with pytest.raises(ValueError, match="模块二尚无可执行规划"):
        build_execution_prompt_from_plan(tmp_path)

    # --- HANDOFF.md 为初始模板，模块二仍是占位符 ---
    (tmp_path / "HANDOFF.md").write_text(default_handoff_template(), encoding="utf-8")
    assert read_handoff_section(tmp_path, 2) == ""
    with pytest.raises(ValueError, match="模块二尚无可执行规划"):
        build_execution_prompt_from_plan(tmp_path)

    # --- 写入模块二正文后：正确剥离 _更新时间: 行并保留正文 ---
    plan_body = "## 架构设计\n\n抽离服务层。\n\n## 原子切片清单\n\n1. 切片 1：改 models.py；\n"
    update_handoff_section(tmp_path, 2, plan_body)
    body = read_handoff_section(tmp_path, 2)
    assert "_更新时间:" not in body
    assert body == plan_body.strip()

    # --- 构造施工提示词：包含切片标签、模块二正文与补充要求 ---
    prompt = build_execution_prompt_from_plan(
        tmp_path, slice_label="切片 1", extra_instruction="跑完单测"
    )
    assert "【切片 1】" in prompt
    assert "切片 1：改 models.py" in prompt
    assert "## 补充要求" in prompt
    assert "跑完单测" in prompt


def test_cli_run_plan_dry_run_and_dispatch(tmp_path: Path, monkeypatch, capsys) -> None:
    """run-plan：dry-run 仅打印施工提示词；派发按引擎路由，暂停拦截文案返回退出码 1。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    plan_body = (
        "## 架构设计\n\n抽离服务层。\n\n"
        "## 原子切片清单\n\n1. 切片 1：改 models.py；\n2. 切片 2：改 routes.py。\n"
    )
    update_handoff_section(ws, 2, plan_body)

    # --- dry-run：不触发任何引擎，仅打印目标引擎与施工提示词 ---
    rc = cli.main(["run-plan", "--workspace", str(ws), "--slice", "切片 1", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "切片 1" in out
    assert "改 models.py" in out

    calls: dict[str, dict] = {}

    # --- --engine workbuddy：路由到 execute_with_workbuddy，退出码 0 ---
    def fake_workbuddy(**kwargs):
        calls["workbuddy"] = kwargs
        return "[execute_with_workbuddy 成功] 已完成切片施工。"

    monkeypatch.setattr("local_cli_bridge.server.execute_with_workbuddy", fake_workbuddy)

    rc = cli.main(["run-plan", "--workspace", str(ws), "--engine", "workbuddy", "--no-handoff"])
    assert rc == 0
    assert "workbuddy" in calls
    assert calls["workbuddy"]["workspace_dir"] == str(ws)
    assert "改 models.py" in calls["workbuddy"]["task"]

    # --- --engine auto --workload small --difficulty hard：路由到 execute_with_qoder ---
    def fake_qoder(**kwargs):
        calls["qoder"] = kwargs
        return "[execute_with_qoder 成功] 已完成切片施工。"

    monkeypatch.setattr("local_cli_bridge.server.execute_with_qoder", fake_qoder)

    rc = cli.main(
        [
            "run-plan", "--workspace", str(ws), "--engine", "auto",
            "--workload", "small", "--difficulty", "hard", "--no-handoff",
        ]
    )
    assert rc == 0
    assert "qoder" in calls
    assert calls["qoder"]["workload"] == "small"
    assert calls["qoder"]["difficulty"] == "hard"

    # --- 引擎返回桥接已暂停文案时：退出码 1 ---
    monkeypatch.setattr(
        "local_cli_bridge.server.execute_with_qoder",
        lambda **kwargs: "[mcp-cli-relay 已暂停] 当前已暂停接收新的外部派单（正在运行中的任务不受影响）。",
    )
    rc = cli.main(["run-plan", "--workspace", str(ws), "--engine", "auto", "--no-handoff"])
    assert rc == 1


def test_cli_scan_with_copy_desktop(tmp_path: Path, monkeypatch) -> None:
    """scan --copy-desktop：摸底写入模块一后自动打包协作包并复制到剪贴板。"""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("def main() -> None:\n    print('hi')\n", encoding="utf-8")

    def fake_scan(workspace_dir, task, model="", write_handoff=True, handoff_path="", wait_sec=None, **_):
        assert Path(workspace_dir).resolve() == ws.resolve()
        assert task == "摸底"
        update_handoff_section(Path(workspace_dir), 1, f"模块一：核心入口 `src/app.py`（任务：{task}）。")
        return "[scan_with_doubao 成功] 摸底完成。"

    monkeypatch.setattr("local_cli_bridge.server.scan_with_doubao", fake_scan)

    copied: list[str] = []
    monkeypatch.setattr(cli, "copy_to_clipboard", lambda text: copied.append(text))

    rc = cli.main(["scan", "--workspace", str(ws), "--task", "摸底", "--copy-desktop"])
    assert rc == 0
    assert len(copied) == 1
    assert "Gemini 桌面端旁路架构协作包" in copied[0]
    assert "src/app.py" in copied[0]

    # 摸底结果已写入模块一
    handoff_text = (ws / "HANDOFF.md").read_text(encoding="utf-8")
    assert "核心入口 `src/app.py`" in handoff_text


def test_cli_status_outputs_markdown_and_json(tmp_path: Path, monkeypatch, capsys) -> None:
    """status：markdown 输出附带开关状态行；--json 输出战报 JSON 文本；均退出 0。"""
    for env_name in (
        "BRIDGE_PAUSED",
        "BRIDGE_RELAY_ENABLED",
        "BRIDGE_DISABLED",
        "BRIDGE_DISABLE_AUTO_HOOK",
        "BRIDGE_AUTO_HOOK_ENABLED",
    ):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    ws = tmp_path / "ws"
    ws.mkdir()

    fake_markdown = "## 桥接战报\n\n- 协作次数: 3\n- 剩余额度: 充足\n"
    fake_json = '{"sessions": 3}'

    def fake_stats(**kwargs):
        return fake_json if kwargs.get("format") == "json" else fake_markdown

    monkeypatch.setattr("local_cli_bridge.server.get_bridge_stats", fake_stats)

    # --- markdown 输出：战报 + 开关状态行 ---
    rc = cli.main(["status", "--workspace", str(ws)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "桥接战报" in out
    assert "多模型接力总开关=运行中" in out
    assert "首轮自动协作提醒=开启" in out

    # --- JSON 输出：仅战报 JSON（附加 paused / auto_hook_enabled 状态字段），无开关状态行 ---
    rc = cli.main(["status", "--workspace", str(ws), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"sessions": 3' in out
    assert '"paused": false' in out
    assert '"auto_hook_enabled": true' in out
    assert "多模型接力总开关" not in out
