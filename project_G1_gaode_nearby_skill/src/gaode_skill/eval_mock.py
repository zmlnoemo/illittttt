"""Mock 模式下的评测入口：无需任何 API Key 即可产出完整评测报告。

用法::

    python -m gaode_skill.cli eval-mock --out artifacts/eval_report_mock.json

该入口验证的是**评测流水线本身**（流程执行 → 轨迹复算 → 规则校验 →
加权汇总 → 报告落盘）。接入真实高德 Key 后，用 ``eval`` 子命令跑同一套
用例即可得到真实数据下的分数。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gaode_skill.agent import ReferenceExecutor, TravelMode, parse_request  # noqa: E402
from gaode_skill.evaluation import compute_total, evaluate_rules  # noqa: E402
from gaode_skill.metrics import compute_process_metrics  # noqa: E402
from gaode_skill.mock_amap import MockAmapClient, MockAmapConfig  # noqa: E402

sys.path.insert(0, str(PROJECT_ROOT / "evals"))
from cases import CASES, EvalCase  # noqa: E402

#: 每个用例对应的 mock 场景配置，用于覆盖各条异常分支。
MOCK_SCENARIOS: dict[str, MockAmapConfig] = {
    "normal_coffee_15min": MockAmapConfig(),
    "time_limit_5min": MockAmapConfig(),
    "preference_nearest_first": MockAmapConfig(),
    "short_walk_pharmacy": MockAmapConfig(),
    "sparse_result_bookstore": MockAmapConfig(),
    "impossible_requirement": MockAmapConfig(empty=True),
    "unverifiable_attribute": MockAmapConfig(),
    "missing_origin": MockAmapConfig(),
    "count_limit_2": MockAmapConfig(),
    "long_walk_25min": MockAmapConfig(),
    "bicycling_coffee_20min": MockAmapConfig(),
    "driving_mall_30min": MockAmapConfig(),
    "transit_park_40min": MockAmapConfig(),
    "default_mode_walk_15min": MockAmapConfig(),
    # 验证型：品牌存在 → Mock 的品牌检索会命中星巴克
    "verify_brand_exists": MockAmapConfig(),
    # 验证型：品牌不存在 → Mock 品牌检索返回空，模拟"附近确实没有这家店"
    "verify_brand_missing": MockAmapConfig(),
}


def _case_parsed(case: EvalCase):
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
    if case.mode:
        parsed.mode = TravelMode(case.mode)
        # 用例显式指定了方式 → 视为用户显式要求，规则校验会检查接口是否匹配。
        # 但「default_mode_walk_15min」用例恰恰验证「未说明时默认步行」，
        # 这种情况不应强制要求"显式"。
        parsed.mode_explicit = case.case_id != "default_mode_walk_15min"
    # 验证型用例：解析器已识别出 verify_target，
    # 但 typecode_prefix 用例字段给了（用于"未命中时给同类退路"），
    # 不应因此把意图降级成探索型。
    if case.case_id.startswith("verify_"):
        parsed.verify_target = _case_verify_target(case)
        if not parsed.verify_category:
            parsed.verify_category = case.category
            parsed.verify_typecode_prefix = case.typecode_prefix
    return parsed


def _case_verify_target(case: EvalCase) -> str:
    """从验证型用例的 request 中取出被问的那一家店名。"""
    match = re.search(r"附近有(.+?)吗", case.request)
    return match.group(1).strip() if match else ""


def run_mock_eval(out_path: Path) -> dict:
    """跑完整个用例集，产出报告。"""
    started = datetime.now(timezone.utc)
    cases_out: list[dict] = []

    for case in CASES:
        config = MOCK_SCENARIOS.get(case.case_id, MockAmapConfig())
        client = MockAmapClient(config)
        case_started = datetime.now(timezone.utc)
        result = ReferenceExecutor(client).run(case.request)
        wall_ms = int(
            (datetime.now(timezone.utc) - case_started).total_seconds() * 1000
        )
        parsed = _case_parsed(case)
        rules = evaluate_rules(result.answer, parsed, client.trace())

        total = compute_total(
            rules.authenticity_score,
            rules.requirement_score,
            0.0,  # AI 评审在 mock 模式下留空
            0.0,
            max_points=20.0,
        )
        cases_out.append(
            {
                "case_id": case.case_id,
                "scenario": case.scenario,
                "expectation": case.expectation,
                "tags": case.tags,
                "status": result.status,
                "authenticity": round(rules.authenticity_score, 3),
                "requirement": round(rules.requirement_score, 3),
                "rule_total": round(total, 2),
                "answer": result.answer,
                "notes": result.notes,
                "candidates": result.candidates,
                "rule_checks": rules.checks,
                # 过程层度量：调用规模 / 成功率 / 耗时 / 方式对齐
                "process": compute_process_metrics(
                    client.trace(),
                    expected_mode=parsed.mode.value,
                    wall_elapsed_ms=wall_ms,
                ).to_dict(),
                "trace": [
                    {"tool": c["tool"], "params": c["params"], "ok": c["ok"]}
                    for c in client.trace()
                ],
            }
        )

    finished = datetime.now(timezone.utc)

    # ---- 过程层汇总 ----
    total_calls = sum(c["process"]["tool_calls"] for c in cases_out)
    total_failed = sum(c["process"]["tool_failed"] for c in cases_out)
    aligned = [c for c in cases_out if c["process"]["mode_aligned"]]
    with_route = [c for c in cases_out if c["process"]["has_route_call"]]

    report = {
        "mode": "mock",
        "generated_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 2),
        "weights": {"authenticity": 0.4, "requirement": 0.3, "reasonableness": 0.2, "clarity": 0.1},
        "note": "mock 模式下只计规则校验（真实性+需求满足），AI 评审维度为 0，总分按 20 分制换算。",
        "summary": {
            "cases": len(cases_out),
            "avg_authenticity": round(sum(c["authenticity"] for c in cases_out) / len(cases_out), 3),
            "avg_requirement": round(sum(c["requirement"] for c in cases_out) / len(cases_out), 3),
            "avg_rule_total": round(sum(c["rule_total"] for c in cases_out) / len(cases_out), 2),
        },
        "process_summary": {
            "total_tool_calls": total_calls,
            "tool_success_rate": round(
                (total_calls - total_failed) / total_calls, 4
            ) if total_calls else 0.0,
            "mode_aligned_cases": len(aligned),
            "mode_aligned_total": len(cases_out),
            "cases_with_route_call": len(with_route),
            "avg_tool_calls_per_case": round(total_calls / len(cases_out), 2),
            "avg_elapsed_ms_per_case": round(
                sum(c["process"]["total_elapsed_ms"] for c in cases_out) / len(cases_out), 1
            ),
        },
        "cases": cases_out,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    out = PROJECT_ROOT / "artifacts" / "eval_report_mock.json"
    report = run_mock_eval(out)
    print(f"报告已写入 {out}")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    for case in report["cases"]:
        flag = "OK " if case["authenticity"] == 1.0 and case["requirement"] == 1.0 else "!! "
        print(
            f"{flag}{case['case_id']:<32} 真实={case['authenticity']:.2f} "
            f"需求={case['requirement']:.2f} 状态={case['status']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
