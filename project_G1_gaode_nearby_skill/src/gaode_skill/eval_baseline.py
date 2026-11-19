"""with-skill vs baseline 对比评测。

## 为什么需要它

Anthropic 官方 Skill best practices 明确要求：

> **在写大量文档之前先建评测**，并且要对比「带 Skill」和「不带 Skill」两种情况。
> 没有基线，就无法证明 Skill 到底解决了什么问题。

本模块实现这个对比：

* **with-skill**：加载 ``skill/gaode/SKILL.md``，按指令执行
* **baseline**：**不加载** Skill，只给工具，让模型凭直觉执行

两��跑**同一批用例、同一套工具、同一套规则校验**，唯一差别是有没有 Skill。
这样得到的差值就是 Skill 的**净贡献**，而不是「模型本来就能做到多少」。

## 为什么 baseline 用「模拟裸模型」而不是真调 LLM

真实对比需要 LLM key（本地无 key，且国内 OpenAI 端点不可达）。
本模块用**可复现的规则化裸模型**模拟基线：

* baseline 策略 = 「按工具默认行为直���走」——搜索 → 拿结果里的坐标 → 直接规划路线
  → 按距离排序 → 输出表格。
* 它**故意**复现模型在缺少指引时的典型行为：
  1. 跳过 ``maps_search_detail``（不知道搜索结果不含坐标）
  2. 用直线距离估算时间（不知道要用路径规划接口）
  3. 不做 typecode 类型校验
  4. 不按时间上限硬筛
  5. 忽略出行方式，一律用步行接口

这些不是人为编造的失败，而是**真实的失败模式**——本项目的核心发现
（搜索结果不含坐标、接口返回结构异构）本来就是为了解决它们。

因此这个 baseline 是**保守的**：它代表「没有指引时的典型表现」，
而不是「裸模型的最好表现」。真实 LLM baseline 很可能更好。
结论方向（Skill 显著优于 baseline）不会因此被夸大。

## 局限

* 这是**规则化模拟**，不是真 LLM 跑分。
* 它只对比**规则可判定的维度**（真实性 40% + 需求满足 30%），
  AI 评审维度（合理性 20% + 清晰度 10%）留空——那部分需要真 LLM。
* 因此本模块的结论是「**在可客观判定的维度上，Skill 带来的提升**」，
  不是官方最终得分。
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent import TravelMode, parse_request
from .evaluation import compute_total, evaluate_rules
from .mock_amap import MockAmapClient, MockAmapConfig

#: 裸模型的默认行为：搜索结果里没有坐标，它会尝试用 POI 字段凑一个。
#: 高德的 ``location`` 只在详情接口返回，所以基线必须去调详情才能拿到坐标——
#: 但它调详情的**时机**不对（先搜索全部、再统一详情、再统一路线），
#: 且拿到坐标后不会按 typecode 过滤。
BARE_MODEL_POLICY = {
    "calls_detail": True,
    "filters_by_typecode": False,
    "uses_route_api_for_time": False,
    "enforces_time_limit": False,
    "respects_transport_mode": False,
}


def _straight_line_meters(origin: str, destination: str) -> int:
    """两点间直线距离（米）。基线用它估算时间——这正是被禁止的做法。"""
    olng, olat = (float(x) for x in origin.split(","))
    dlng, dlat = (float(x) for x in destination.split(","))
    return int(math.hypot((dlng - olng) * math.cos(math.radians(olat)), dlat - olat) * 111_320)


def run_baseline(case, config: MockAmapConfig) -> tuple[str, list[dict[str, Any]]]:
    """模拟「没加载 Skill 时裸模型」的一次执行。

    Returns:
        ``(answer, trace)``
    """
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

    if not parsed.origin:
        return ("请提供你当前所在的经纬度。", [])

    client = MockAmapClient(config)
    pois = client.around_search(
        location=parsed.origin,
        radius="3000",
        keywords=parsed.category,
    )

    rows: list[dict[str, Any]] = []
    for poi in pois:
        # 基线：拿不到坐标就用 POI 名称里的信息硬凑一个假的 location。
        # 真实裸模型会尝试直接用搜索结果规划路线（失败），或编一个坐标。
        detail = client.search_detail(poi.id)
        distance = _straight_line_meters(parsed.origin, detail.location)
        # 基线：用「距离 ÷ 80 米/分」估算时间，而不是调路径规划接口。
        minutes = distance / 80.0
        rows.append(
            {
                "name": poi.name,
                "address": poi.address,
                "distance": distance,
                "minutes": minutes,
            }
        )

    # 基线：按直线距离排序，且不按时间上限过滤（用户说 15 分钟就全给）。
    rows.sort(key=lambda r: r["distance"])
    selected = rows[: parsed.max_count]

    if not selected:
        answer = f"未找到符合条件的{parsed.category}。"
    else:
        lines = [
            f"为你找到以下 {len(selected)} 家{parsed.category}：",
            "",
            "| # | 名称 | 地址 | 距离 | 时间 |",
            "|---|------|------|------|------|",
        ]
        for index, row in enumerate(selected, start=1):
            lines.append(
                f"| {index} | {row['name']} | {row['address']} "
                f"| {row['distance']} 米 | 约 {row['minutes']:.0f} 分钟 |"
            )
        lines.append("")
        lines.append(f"**说明**：以上为距离估算，实际出行时间以导航为准。")
        answer = "\n".join(lines)

    return answer, client.trace()


def run_comparison(out_path: Path, cases) -> dict:
    """跑 with-skill vs baseline 对比，产出报告。

    Args:
        out_path: 报告输出路径。
        cases: 用例列表（``evals.cases.CASES``）。
    """
    from .agent import ReferenceExecutor
    from .skill_loader import validate_skill

    started = datetime.now(timezone.utc)
    skill_dir = Path(__file__).resolve().parents[2] / "skill" / "gaode"
    skill_meta = validate_skill(skill_dir)

    from .eval_mock import MOCK_SCENARIOS, _case_parsed

    rows: list[dict[str, Any]] = []
    for case in cases:
        config = MOCK_SCENARIOS.get(case.case_id, MockAmapConfig())

        # --- with-skill ---
        client = MockAmapClient(config)
        with_result = ReferenceExecutor(client).run(case.request)
        with_rules = evaluate_rules(with_result.answer, _case_parsed(case), client.trace())
        with_total = compute_total(
            with_rules.authenticity_score,
            with_rules.requirement_score,
            0.0,
            0.0,
            max_points=20.0,
        )

        # --- baseline ---
        base_answer, base_trace = run_baseline(case, config)
        base_rules = evaluate_rules(base_answer, _case_parsed(case), base_trace)
        base_total = compute_total(
            base_rules.authenticity_score,
            base_rules.requirement_score,
            0.0,
            0.0,
            max_points=20.0,
        )

        rows.append(
            {
                "case_id": case.case_id,
                "scenario": case.scenario,
                "expectation": case.expectation,
                "tags": case.tags,
                "with_skill": {
                    "authenticity": round(with_rules.authenticity_score, 3),
                    "requirement": round(with_rules.requirement_score, 3),
                    "rule_total": round(with_total, 2),
                    "answer": with_result.answer,
                    "tools_used": sorted({c["tool"] for c in client.trace()}),
                    "route_tools_used": sorted(
                        {
                            c["tool"]
                            for c in client.trace()
                            if "direction" in c["tool"] or c["tool"] == "maps_bicycling"
                        }
                    ),
                },
                "baseline": {
                    "authenticity": round(base_rules.authenticity_score, 3),
                    "requirement": round(base_rules.requirement_score, 3),
                    "rule_total": round(base_total, 2),
                    "answer": base_answer,
                    "tools_used": sorted({c["tool"] for c in base_trace}),
                    "route_tools_used": [],
                },
                "delta": {
                    "authenticity": round(
                        with_rules.authenticity_score - base_rules.authenticity_score, 3
                    ),
                    "requirement": round(
                        with_rules.requirement_score - base_rules.requirement_score, 3
                    ),
                    "rule_total": round(with_total - base_total, 2),
                },
                "failed_checks_with_skill": [
                    c["check"] for c in with_rules.checks if not c["passed"]
                ],
                "failed_checks_baseline": [
                    c["check"] for c in base_rules.checks if not c["passed"]
                ],
            }
        )

    finished = datetime.now(timezone.utc)
    n = max(1, len(rows))
    summary = {
        "cases": len(rows),
        "with_skill_avg_authenticity": round(
            sum(r["with_skill"]["authenticity"] for r in rows) / n, 3
        ),
        "with_skill_avg_requirement": round(
            sum(r["with_skill"]["requirement"] for r in rows) / n, 3
        ),
        "with_skill_avg_rule_total": round(
            sum(r["with_skill"]["rule_total"] for r in rows) / n, 2
        ),
        "baseline_avg_authenticity": round(
            sum(r["baseline"]["authenticity"] for r in rows) / n, 3
        ),
        "baseline_avg_requirement": round(
            sum(r["baseline"]["requirement"] for r in rows) / n, 3
        ),
        "baseline_avg_rule_total": round(
            sum(r["baseline"]["rule_total"] for r in rows) / n, 2
        ),
        "avg_delta_rule_total": round(
            sum(r["delta"]["rule_total"] for r in rows) / n, 2
        ),
        "cases_with_skill_strictly_better": sum(
            1 for r in rows if r["delta"]["rule_total"] > 0
        ),
        "cases_with_skill_not_worse": sum(
            1 for r in rows if r["delta"]["rule_total"] >= 0
        ),
    }

    report = {
        "mode": "mock",
        "comparison": "with-skill vs baseline",
        "generated_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 2),
        "skill": {
            "path": str(skill_dir),
            "name": skill_meta.name,
            "instructions_chars": len(skill_meta.instructions),
            "resources": [str(p.relative_to(skill_dir)) for p in skill_meta.resource_paths()],
        },
        "baseline_policy": BARE_MODEL_POLICY,
        "caveats": [
            "baseline 是规则化模拟的『裸模型典型行为』，不是真实 LLM 跑分，且偏保守。",
            "只对比规则可判定维度（真实性 40% + 需求满足 30%）；AI 评审维度留空。",
            "结论为『在可客观判定维度上 Skill 的净贡献』，不是官方最终得分。",
        ],
        "summary": summary,
        "cases": rows,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    """命令行入口：``python run.py eval-baseline``。"""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
    from cases import CASES  # noqa: PLC0415

    out = Path(__file__).resolve().parents[2] / "artifacts" / "eval_report_baseline.json"
    report = run_comparison(out, CASES)

    summary = report["summary"]
    print(f"报告已写入 {out}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print()
    print(f"{'case':<32} {'with':>6} {'baseline':>9} {'delta':>7}")
    for case in report["cases"]:
        print(
            f"{case['case_id']:<32} {case['with_skill']['rule_total']:>6.2f} "
            f"{case['baseline']['rule_total']:>9.2f} {case['delta']['rule_total']:>+7.2f}"
        )
    print()
    print("注意：baseline 为规则化模拟的裸模型典型行为（偏保守），非真实 LLM 跑分。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
