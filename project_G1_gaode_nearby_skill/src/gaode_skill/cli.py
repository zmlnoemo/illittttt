"""评测入口：跑用例 → 打分 → 出报告。

用法::

    python -m gaode_skill.cli eval --executor reference
    python -m gaode_skill.cli eval --executor llm --model qwen-max --base-url https://dashscope.aliyuncs.com/compatible-mode/v1
    python -m gaode_skill.cli lint --skill ../../projects/_work/powercontext/gaode

环境变量：
    AMAP_MAPS_API_KEY  高德 Web 服务 API Key（必需）
    LLM_API_KEY        LLM 平台 Key（``--executor llm`` 时必需）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gaode_skill.agent import ReferenceExecutor, SkillAgent, parse_request  # noqa: E402
from gaode_skill.amap_client import AmapClient, AmapError  # noqa: E402
from gaode_skill.dotenv import load_dotenv  # noqa: E402
from gaode_skill.evaluation import (  # noqa: E402
    CaseScore,
    compute_total,
    evaluate_rules,
    judge_with_llm,
)
from gaode_skill.llm import ChatLLM  # noqa: E402
from gaode_skill.skill_loader import validate_skill  # noqa: E402

sys.path.insert(0, str(PROJECT_ROOT / "evals"))
from cases import CASES, EvalCase  # noqa: E402


def _case_parsed(case: EvalCase):
    """用用例的结构化真值覆盖自然语言解析结果，保证校验基准稳定。"""
    parsed = parse_request(case.request)
    if case.origin:
        parsed.origin = case.origin
    if case.city:
        parsed.city = case.city
    if case.category:
        parsed.category = case.category
    if case.typecode_prefix:
        parsed.typecode_prefix = case.typecode_prefix
    parsed.max_minutes = case.max_minutes
    parsed.max_count = case.max_count
    return parsed


def run_case(
    case: EvalCase,
    client: AmapClient,
    *,
    executor: str,
    llm: ChatLLM | None = None,
    skill_instructions: str = "",
) -> tuple[CaseScore, dict]:
    """执行单个用例并完成规则校验。"""
    score = CaseScore(case_id=case.case_id)
    parsed = _case_parsed(case)

    if executor == "reference":
        runner = ReferenceExecutor(client)
        result = runner.run(case.request)
        # 用例真值回填，保证真值与用例一致
        result.parsed = parsed.to_dict()
    else:
        assert llm is not None
        runner = SkillAgent(llm, client, skill_instructions)
        result = runner.run(case.request)

    rules = evaluate_rules(result.answer, parsed, result.trace)
    score.authenticity = rules.authenticity_score
    score.requirement = rules.requirement_score
    score.detail = {
        "scenario": case.scenario,
        "expectation": case.expectation,
        "status": result.status,
        "answer": result.answer,
        "notes": result.notes,
        "candidates": result.candidates,
        "rule_checks": rules.checks,
        "trace_summary": _summarize_trace(result.trace),
    }
    return score, result


def _summarize_trace(trace: list[dict]) -> list[dict]:
    """精简轨迹用于报告展示。"""
    summary = []
    for call in trace:
        summary.append(
            {
                "tool": call.get("tool"),
                "params": call.get("params"),
                "ok": call.get("ok"),
                "error": call.get("error", ""),
            }
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="gaode_skill", description="周边探索 Skill 评测工具")
    sub = parser.add_subparsers(dest="command", required=True)

    eval_parser = sub.add_parser("eval", help="运行评测用例集")
    eval_parser.add_argument(
        "--executor",
        choices=["reference", "llm"],
        default="reference",
        help="reference=确定性流程基线；llm=模型按 SKILL.md 自主执行",
    )
    eval_parser.add_argument(
        "--skill", default=str(PROJECT_ROOT.parent.parent / "project_G1_gaode_nearby_skill" / "skill" / "gaode")
    )
    eval_parser.add_argument("--model", default=os.environ.get("LLM_MODEL", "qwen-max"))
    eval_parser.add_argument(
        "--base-url",
        default=os.environ.get("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    )
    eval_parser.add_argument("--judge-model", default=os.environ.get("JUDGE_MODEL", "qwen-max"))
    eval_parser.add_argument("--judge-base-url", default=os.environ.get("JUDGE_BASE_URL"))
    eval_parser.add_argument("--out", default=str(PROJECT_ROOT / "artifacts" / "eval_report.json"))
    eval_parser.add_argument("--no-judge", action="store_true", help="跳过 AI 评审，仅跑规则校验")
    eval_parser.add_argument("--case", action="append", default=None, help="只跑指定 case_id（可重复）")
    eval_parser.add_argument("--max-points", type=float, default=20.0)

    lint_parser = sub.add_parser(
        "lint",
        help="校验 SKILL.md：RFC1351 baseline + 写作规范质量检查",
    )
    lint_parser.add_argument("--skill", required=True)
    lint_parser.add_argument(
        "--strict",
        action="store_true",
        help="把 warning 也视为失败（用于 CI）",
    )

    args = parser.parse_args(argv)

    if args.command == "lint":
        package = validate_skill(Path(args.skill))
        print(json.dumps(package.to_dict(), ensure_ascii=False, indent=2))

        # 质量层检查（best practices 可自动化部分）
        from .skill_lint import lint_skill

        report = lint_skill(Path(args.skill))
        print()
        print("=== 写作规范检查 ===")
        print(
            f"正文 {report.metrics['body_lines']} 行 / "
            f"约 {report.metrics['body_tokens_est']} tokens / "
            f"description {report.metrics['description_chars']} 字符 / "
            f"表格 {report.metrics['table_rows']} 行"
        )
        for finding in report.findings:
            # 全部用 ASCII 标记，避免 Windows GBK 控制台编码问题
            mark = {"error": "[X]", "warning": "[!]", "info": "[i]"}[finding.level]
            line = f"  {mark} [{finding.code}] {finding.message}"
            if finding.hint:
                line += f"\n      -> {finding.hint}"
            print(line)
        counts = {
            "error": len(report.errors),
            "warning": len(report.warnings),
            "info": len([f for f in report.findings if f.level == "info"]),
        }
        print(f"  合计：{counts['error']} error / {counts['warning']} warning / {counts['info']} info")
        if report.ok and not (args.strict and report.warnings):
            # 避免 Windows GBK 控制台编码问题
            print("  [OK] 通过")
            return 0
        return 1

    return _run_eval(args)


def _run_eval(args) -> int:
    api_key = os.environ.get("AMAP_MAPS_API_KEY", "")
    if not api_key:
        print("ERROR: 缺少 AMAP_MAPS_API_KEY 环境变量", file=sys.stderr)
        return 2

    skill_instructions = ""
    try:
        package = validate_skill(Path(args.skill))
        skill_instructions = package.instructions
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: SKILL.md 校验失败（{exc}），继续评测", file=sys.stderr)

    llm = None
    judge_llm = None
    if args.executor == "llm" or not args.no_judge:
        llm = ChatLLM(model=args.model, base_url=args.base_url)
        judge_llm = ChatLLM(
            model=args.judge_model,
            base_url=args.judge_base_url or args.base_url,
        )

    cases = CASES
    if args.case:
        wanted = set(args.case)
        cases = [c for c in CASES if c.case_id in wanted]

    scores: list[CaseScore] = []
    started = datetime.now(timezone.utc)

    for case in cases:
        print(f"[case] {case.case_id} ({case.scenario})", flush=True)
        client = AmapClient(api_key)
        try:
            score, result = run_case(
                case,
                client,
                executor=args.executor,
                llm=llm,
                skill_instructions=skill_instructions,
            )
        except AmapError as exc:
            print(f"  ERROR 高德接口失败: {exc}", file=sys.stderr)
            score = CaseScore(case_id=case.case_id)
            score.detail = {"error": str(exc)}
            scores.append(score)
            continue

        if judge_llm is not None and not args.no_judge:
            rules = evaluate_rules(result.answer, _case_parsed(case), result.trace)
            judge = judge_with_llm(judge_llm, case.request, result.answer, result.trace, rules)
            score.reasonableness = judge.reasonableness / 10
            score.clarity = judge.clarity / 10
            score.detail["judge"] = judge.to_dict()

        score.total = compute_total(
            score.authenticity,
            score.requirement,
            score.reasonableness,
            score.clarity,
            max_points=args.max_points,
        )
        scores.append(score)
        print(
            f"  真实={score.authenticity:.2f} 需求={score.requirement:.2f} "
            f"合理={score.reasonableness:.2f} 清晰={score.clarity:.2f} 总分={score.total:.2f}",
            flush=True,
        )

    finished = datetime.now(timezone.utc)
    report = {
        "generated_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 1),
        "executor": args.executor,
        "max_points": args.max_points,
        "weights": {"authenticity": 0.4, "requirement": 0.3, "reasonableness": 0.2, "clarity": 0.1},
        "summary": {
            "cases": len(scores),
            "avg_total": round(sum(s.total for s in scores) / len(scores), 2) if scores else 0,
            "avg_authenticity": round(sum(s.authenticity for s in scores) / len(scores), 3) if scores else 0,
            "avg_requirement": round(sum(s.requirement for s in scores) / len(scores), 3) if scores else 0,
            "avg_reasonableness": round(sum(s.reasonableness for s in scores) / len(scores), 3) if scores else 0,
            "avg_clarity": round(sum(s.clarity for s in scores) / len(scores), 3) if scores else 0,
        },
        "cases": [s.to_dict() for s in scores],
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已写入 {out_path}")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
