"""Skill 写作规范检查器（``skill_lint``）的测试。"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from gaode_skill.skill_lint import estimate_tokens, lint_skill

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = PROJECT_ROOT / "skill" / "gaode"


def _write_skill(tmp_path: Path, body: str, description: str, name: str = "demo") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}",
        encoding="utf-8",
    )
    return root


# ------------------------------------------------------------------
# estimate_tokens
# ------------------------------------------------------------------


def test_estimate_tokens_scales_with_content():
    short = estimate_tokens("短")
    long = estimate_tokens("中" * 3000)
    assert long > short * 100


def test_estimate_tokens_counts_english_words():
    assert estimate_tokens("a " * 100) > estimate_tokens("a " * 10)


# ------------------------------------------------------------------
# 本项目 Skill 包必须零 error
# ------------------------------------------------------------------


def test_project_skill_has_no_errors():
    report = lint_skill(SKILL_DIR)
    assert report.ok, [f.to_dict() for f in report.errors]


def test_project_skill_metrics_are_within_budget():
    report = lint_skill(SKILL_DIR)
    assert report.metrics["body_lines"] <= 500
    assert report.metrics["body_tokens_est"] <= 5000
    assert report.metrics["description_chars"] <= 1024


def test_project_skill_uses_progressive_disclosure():
    """本项目应把 typecode / 方式对照表拆到 references/，而不是全塞进正文。"""
    report = lint_skill(SKILL_DIR)
    assert (SKILL_DIR / "references" / "typecodes.md").is_file()
    assert (SKILL_DIR / "references" / "transport-modes.md").is_file()
    # 正文里的表格行数应显著少于拆表前
    assert report.metrics["table_rows"] < 60


# ------------------------------------------------------------------
# 检查项
# ------------------------------------------------------------------


def test_c03_flags_short_description(tmp_path):
    root = _write_skill(tmp_path, "正文", '"简短"')
    report = lint_skill(root)
    assert any(f.code == "C03" for f in report.warnings)


def test_c04_flags_missing_trigger_hints(tmp_path):
    body = textwrap.dedent(
        """
        ## 何时使用
        做一个东西。

        | a | b |
        |---|---|
        | 1 | 2 |

        示例：
        Input: x
        Output: y
        """
    )
    # 这段描述刻意不含任何场景线索词（当/时/附近/用户/场景…）
    long_desc = "功能说明" + "填充文字" * 20  # 长度足够通过 C03，但无任何场景线索词
    assert len(long_desc) >= 80
    root = _write_skill(tmp_path, body, f'"{long_desc}"')
    report = lint_skill(root)
    codes = {f.code for f in report.findings}
    assert "C04" in codes


def test_c06_flags_too_many_body_lines(tmp_path):
    body = "\n".join(f"第 {i} 行内容" for i in range(600))
    root = _write_skill(tmp_path, body, '"这是一个足够长的描述文字以便通过最小长度检查并且包含触发场景当用户需要时使用"')
    report = lint_skill(root)
    assert any(f.code == "C06" for f in report.errors)


def test_c08_flags_missing_reference_file(tmp_path):
    body = "见 `references/nope.md` 这一节。\n\n何时使用\n\n示例\n"
    root = _write_skill(tmp_path, body, '"一个描述足够长并且提到当用户使用时的场景关键词用于通过检查"')
    report = lint_skill(root)
    assert any(f.code == "C08" for f in report.warnings)


def test_c09_flags_nested_reference(tmp_path):
    root = tmp_path / "demo"
    (root / "references").mkdir(parents=True)
    (root / "SKILL.md").write_text(
        "---\nname: demo\ndescription: "
        '"一个描述足够长并且提到当用户使用时的场景关键词用于通过检查"\n---\n\n'
        "见 `references/a.md`。\n\n何时使用\n\n示例\n",
        encoding="utf-8",
    )
    (root / "references" / "a.md").write_text(
        "进一步见 `references/b.md`。", encoding="utf-8"
    )
    report = lint_skill(root)
    assert any(f.code == "C09" for f in report.warnings)


def test_c11_flags_missing_when_to_use(tmp_path):
    body = "## 流程\n\n1. 做一件事\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n示例：\nInput: x\nOutput: y\n"
    root = _write_skill(tmp_path, body, '"一个描述足够长并且提到当用户使用时的场景关键词用于通过检查"')
    report = lint_skill(root)
    assert any(f.code == "C11" for f in report.warnings)


def test_c13_flags_missing_example(tmp_path):
    body = "## 何时使用\n\n做一件事。\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    root = _write_skill(tmp_path, body, '"一个描述足够长并且提到当用户使用时的场景关键词用于通过检查"')
    report = lint_skill(root)
    assert any(f.code == "C13" for f in report.warnings)


def test_baseline_violation_raises(tmp_path):
    """RFC 1351 baseline 不过时，lint 应直接抛错而不是给 findings。"""
    from gaode_skill.skill_loader import SkillValidationError

    root = tmp_path / "demo"
    root.mkdir()
    (root / "SKILL.md").write_text("---\nname: Wrong-Name\ndescription: x\n---\n正文\n", encoding="utf-8")
    with pytest.raises(SkillValidationError):
        lint_skill(root)
