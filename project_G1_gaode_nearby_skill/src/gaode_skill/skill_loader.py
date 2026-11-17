"""Skill 文件加载与校验。

对齐 PowerContext RFC 1351「标准 Skill 包生命周期」定义的 package baseline：

* package root 含 UTF-8 ``SKILL.md``
* YAML frontmatter 含必需的 ``name`` 与 ``description``
* ``name`` 由 1–64 个小写字母、数字或单个连字符组成，
  不能以连字符开头/结尾，不能包含连续连字符，且**必须与目录名一致**
* ``description`` 非空且最多 1024 字符
* 保留 ``license`` / ``compatibility`` / ``metadata`` / ``allowed-tools`` 等可选字段
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

NAME_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
MAX_DESCRIPTION_LENGTH = 1024


class SkillValidationError(ValueError):
    """SKILL.md 不满足 package baseline。"""


@dataclass
class SkillPackage:
    """一个标准 Skill 包。"""

    root: Path
    name: str
    description: str
    instructions: str
    metadata: dict[str, Any]

    @property
    def skill_md(self) -> Path:
        return self.root / "SKILL.md"

    def resource_paths(self) -> list[Path]:
        """包内除入口外的额外资源文件。"""
        skip = {"SKILL.md"}
        return [
            path
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
            and path.name not in skip
            and ".git" not in path.parts
            and "__pycache__" not in path.parts
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "metadata": self.metadata,
            "instructions_chars": len(self.instructions),
            "resources": [str(p.relative_to(self.root)) for p in self.resource_paths()],
        }


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """拆分 YAML frontmatter 与正文。

    Raises:
        SkillValidationError: 缺少 frontmatter 或 frontmatter 不是合法 YAML 映射。
    """
    if not text.startswith("---"):
        raise SkillValidationError("SKILL.md must start with YAML frontmatter ('---')")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise SkillValidationError("SKILL.md frontmatter is not closed")
    try:
        front = yaml.safe_load(parts[1])
    except yaml.YAMLError as exc:
        raise SkillValidationError(f"invalid YAML frontmatter: {exc}") from exc
    if not isinstance(front, dict):
        raise SkillValidationError("frontmatter must be a YAML mapping")
    return front, parts[2].lstrip("\n")


def validate_skill(root: Path) -> SkillPackage:
    """加载并校验目录 ``root`` 下的 Skill 包。

    Args:
        root: 包根目录，必须包含 ``SKILL.md``。

    Returns:
        校验通过的 :class:`SkillPackage`。

    Raises:
        SkillValidationError: 违反 package baseline 的任一条件。
    """
    skill_md = root / "SKILL.md"
    if not skill_md.is_file():
        raise SkillValidationError(f"missing SKILL.md in {root}")

    text = skill_md.read_text(encoding="utf-8")
    front, body = parse_frontmatter(text)

    name = front.get("name")
    if not isinstance(name, str) or not name:
        raise SkillValidationError("frontmatter.name is required and must be a string")
    if len(name) > 64:
        raise SkillValidationError(f"frontmatter.name exceeds 64 characters: {len(name)}")
    if not NAME_PATTERN.match(name):
        raise SkillValidationError(
            "frontmatter.name must be 1-64 lowercase letters/digits/single hyphens, "
            "no leading/trailing hyphen, no consecutive hyphens"
        )
    if name != root.resolve().name:
        raise SkillValidationError(
            f"frontmatter.name ({name!r}) must match package directory name ({root.resolve().name!r})"
        )

    description = front.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillValidationError("frontmatter.description is required and must be non-empty")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise SkillValidationError(
            f"frontmatter.description exceeds {MAX_DESCRIPTION_LENGTH} characters: {len(description)}"
        )

    if not body.strip():
        raise SkillValidationError("SKILL.md body (instructions) must not be empty")

    metadata = {k: v for k, v in front.items() if k not in ("name", "description")}
    return SkillPackage(
        root=root,
        name=name,
        description=description,
        instructions=body,
        metadata=metadata,
    )
