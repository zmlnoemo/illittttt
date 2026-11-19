"""Skill 包写作规范检查器（超出 RFC 1351 baseline 的质量层）。

RFC 1351 baseline 只管**能不能加载**（name 格式、description 长度、正文非空）。
本模块管**写得好不好**——把 Anthropic 官方 best practices 里可自动化的部分变成可执行检查。

分三档：

* ``error``   —— 违反硬性规范，必须修
* ``warning`` —— 偏离最佳实践，建议修
* ``info``    —— 提示性信息

## 检查项

| 编号 | 检查 | 级别 |
|---|---|---|
| C01 | description 存在且非空 | error |
| C02 | description ≤ 1024 字符 | error |
| C03 | description 长度 ≥ 80 字符（信息量足够才能触发） | warning |
| C04 | description 含触发词/场景线索 | warning |
| C05 | description 为第三人称（不含「我」「你」开头的人称表述） | warning |
| C06 | 正文 ≤ 500 行 | error |
| C07 | 正文 token 估算 ≤ 5000 | warning |
| C08 | 引用文件存在且被 SKILL.md 提及 | warning |
| C09 | 引用深度 ≤ 1 层（无嵌套引用） | warning |
| C10 | references/ 下每个文件 ≤ 300 行则无需目录 | info |
| C11 | 正文含「何时使用」类指引 | warning |
| C12 | 含表格（结构化约束优于散文） | info |
| C13 | 含示例（Input → Output） | warning |
| C14 | 存在可执行的评测用例 | warning |
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 正文行数上限（Anthropic 官方建议）。
MAX_BODY_LINES = 500

#: 正文 token 估算上限（Anthropic 官方建议）。
MAX_BODY_TOKENS = 5000

#: description 低于此长度通常信息量不足，难以可靠触发。
MIN_DESCRIPTION_LENGTH = 80

#: 常见的「地点名 + 类别」线索词，用于粗判 description 是否含触发线索。
_TRIGGER_HINTS = (
    "当",
    "时",
    "场景",
    "触发",
    "附近",
    "周边",
    "就近",
    "推荐",
    "查询",
    "适用于",
    "使用",
    "例如",
    "如：",
    "用户",
    "需求",
)


@dataclass
class LintFinding:
    """一条检查结果。"""

    code: str
    level: str  # error / warning / info
    message: str
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "level": self.level,
            "message": self.message,
            "hint": self.hint,
        }


@dataclass
class LintReport:
    """整个 Skill 包的检查结果。"""

    root: Path
    findings: list[LintFinding] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def errors(self) -> list[LintFinding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def warnings(self) -> list[LintFinding]:
        return [f for f in self.findings if f.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "ok": self.ok,
            "counts": {
                "error": len(self.errors),
                "warning": len(self.warnings),
                "info": len([f for f in self.findings if f.level == "info"]),
            },
            "metrics": self.metrics,
            "findings": [f.to_dict() for f in self.findings],
        }


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数。

    中文按 ~1.5 字/token，英文按 ~1.3 词/token，中文标点按 ~1.5 字符/token。
    用途是相对比较（是否接近预算），不需要精确。
    """
    cjk = len(re.findall(r"[\u4e00-\u9fa5]", text))
    cjk_punct = len(re.findall(r"[\u3000-\u303f\uff00-\uffef]", text))
    words = len(re.findall(r"[A-Za-z]+", text))
    return int(cjk / 1.5 + cjk_punct / 1.5 + words * 1.3)


def _iter_reference_links(body: str) -> list[str]:
    """找出正文中引用的相对路径（形如 ``references/xxx.md``）。"""
    return re.findall(r"`([A-Za-z0-9_\-./]+\.(?:md|py|json|ya?ml|txt|csv))`", body)


def lint_skill(root: Path) -> LintReport:
    """对一个 Skill 包目录执行规范检查。"""
    from .skill_loader import validate_skill

    report = LintReport(root=root)
    package = validate_skill(root)  # baseline 不通过会直接抛错

    body = package.instructions
    desc = package.description

    # ---------------- description ----------------
    if not desc.strip():
        report.findings.append(
            LintFinding("C01", "error", "description 为空", "必须说明做什么与何时用")
        )
    if len(desc) > 1024:
        report.findings.append(
            LintFinding(
                "C02", "error", f"description 超过 1024 字符（{len(desc)}）", "删减到 1024 以内"
            )
        )
    if 0 < len(desc) < MIN_DESCRIPTION_LENGTH:
        report.findings.append(
            LintFinding(
                "C03",
                "warning",
                f"description 偏短（{len(desc)} 字符）",
                "过短通常信息量不足，难以在真实请求里被正确触发；"
                "建议补上触发场景与用户可能说的话",
            )
        )
    if desc and len(desc) >= MIN_DESCRIPTION_LENGTH:
        if not any(hint in desc for hint in _TRIGGER_HINTS):
            report.findings.append(
                LintFinding(
                    "C04",
                    "warning",
                    "description 缺少触发场景线索",
                    "写明「当用户……时使用」并列出用户可能说的话",
                )
            )
    if re.search(r"(^|[。；，、\s])(我|你)(能|可以|将|会)", desc):
        report.findings.append(
            LintFinding(
                "C05",
                "warning",
                "description 疑似使用第一/第二人称",
                "description 被注入 system prompt，应统一用第三人称"
                "（如「查询附近真实地点并给出推荐」）",
            )
        )

    # ---------------- 正文预算 ----------------
    body_lines = len(body.strip().split("\n"))
    tokens = estimate_tokens(body)
    report.metrics.update(
        {
            "description_chars": len(desc),
            "body_lines": body_lines,
            "body_tokens_est": tokens,
            "table_rows": sum(1 for ln in body.split("\n") if ln.strip().startswith("|")),
        }
    )

    if body_lines > MAX_BODY_LINES:
        report.findings.append(
            LintFinding(
                "C06",
                "error",
                f"正文 {body_lines} 行，超过 {MAX_BODY_LINES} 行上限",
                "把只在一部分激活中用到的内容拆到 references/，SKILL.md 只留指针",
            )
        )
    if tokens > MAX_BODY_TOKENS:
        report.findings.append(
            LintFinding(
                "C07",
                "warning",
                f"正文 token 估算 {tokens}，超过 {MAX_BODY_TOKENS}",
                "精简重复解释；模型已知的常识不必写进 Skill",
            )
        )

    # ---------------- 渐进式披露 ----------------
    links = _iter_reference_links(body)
    referenced_files = set()
    for link in links:
        if "/" in link:
            referenced_files.add(link)

    for link in sorted(referenced_files):
        candidate = root / link
        if not candidate.exists():
            report.findings.append(
                LintFinding(
                    "C08",
                    "warning",
                    f"正文引用了不存在的文件：{link}",
                    "补上该文件，或修正引用路径",
                )
            )

    # 嵌套引用：references/a.md 里再引用 references/b.md
    for link in sorted(referenced_files):
        candidate = root / link
        if not candidate.is_file() or candidate.suffix != ".md":
            continue
        nested_text = candidate.read_text(encoding="utf-8")
        for nested in _iter_reference_links(nested_text):
            if nested.startswith("references/"):
                report.findings.append(
                    LintFinding(
                        "C09",
                        "warning",
                        f"检测到嵌套引用：{link} → {nested}",
                        "官方建议引用只保留一层深；嵌套时模型可能只预览文件头，导致信息不全",
                    )
                )

    # 资源文件行数
    for path in package.resource_paths():
        if path.suffix != ".md":
            continue
        lines = len(path.read_text(encoding="utf-8").split("\n"))
        if lines > 300:
            report.findings.append(
                LintFinding(
                    "C10",
                    "info",
                    f"{path.name} 有 {lines} 行",
                    "超过 300 行的参考文件建议加一个目录（table of contents）",
                )
            )

    # ---------------- 内容组织 ----------------
    if not re.search(r"(何时使用|何时不用|适用场景|使用场景|When to use)", body):
        report.findings.append(
            LintFinding(
                "C11",
                "warning",
                "正文未出现「何时使用/何时不用」指引",
                "补一节说明适用与不适用场景，帮助模型判断边界",
            )
        )

    if report.metrics["table_rows"] == 0:
        report.findings.append(
            LintFinding(
                "C12",
                "info",
                "正文没有表格",
                "枚举值↔取值的映射、条件↔动作适合用表格，模型对表格的遵循度显著高于散文",
            )
        )

    if not re.search(r"(示例|Example|期望行为|预期输出)", body):
        report.findings.append(
            LintFinding(
                "C13",
                "warning",
                "正文缺少示例",
                "补 Input → Output 示例，且要覆盖边界与失败路径，不只是顺利路径",
            )
        )

    # ---------------- 评测 ----------------
    project_root = root.parent.parent
    eval_dirs = [project_root / "evals", project_root / "tests"]
    has_evals = any(
        d.is_dir() and any(d.glob("*.py")) for d in eval_dirs
    )
    if not has_evals:
        report.findings.append(
            LintFinding(
                "C14",
                "warning",
                "未找到配套评测用例",
                "Skill 的质量只能由评测证明；建议至少 3 个针对性场景 + with-skill/baseline 对比",
            )
        )

    return report
