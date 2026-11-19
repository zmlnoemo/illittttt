"""针对 SKILL.md 本身与评测逻辑的单元测试（不依赖网络）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gaode_skill.agent import parse_request, radius_for  # noqa: E402
from gaode_skill.evaluation import (  # noqa: E402
    build_trace_facts,
    compute_total,
    evaluate_rules,
    parse_answer_table,
)
from gaode_skill.skill_loader import SkillValidationError, validate_skill  # noqa: E402

SKILL_DIR = PROJECT_ROOT / "skill" / "gaode"


# ----------------------------------------------------------------------
# SKILL.md 校验
# ----------------------------------------------------------------------
def test_skill_package_passes_rfc1351_baseline():
    package = validate_skill(SKILL_DIR)
    assert package.name == SKILL_DIR.resolve().name
    assert package.description.strip()
    assert len(package.description) <= 1024
    assert len(package.instructions) > 500


def test_skill_documents_required_tool_contract():
    """SKILL.md 必须点明"搜索结果不含坐标、需再查详情"这一关键约束。"""
    package = validate_skill(SKILL_DIR)
    body = package.instructions
    assert "maps_around_search" in body
    assert "maps_text_search" in body
    assert "maps_search_detail" in body
    assert "maps_direction_walking" in body
    assert "不含坐标" in body


def test_skill_states_walking_time_must_come_from_route_query():
    package = validate_skill(SKILL_DIR)
    assert "禁止用直线距离" in package.instructions or "不得" in package.instructions
    assert "duration" in package.instructions


def test_skill_forbids_fabrication_and_requires_unverified_label():
    package = validate_skill(SKILL_DIR)
    assert "未核实" in package.instructions
    assert "编造" in package.instructions


def test_skill_documents_output_format_and_error_handling():
    package = validate_skill(SKILL_DIR)
    body = package.instructions
    assert "地址" in body and "步行距离" in body and "步行时间" in body
    assert "异常" in body or "失败" in body


def test_skill_radius_formula_matches_implementation():
    """SKILL.md 里的半径换算公式必须与 radius_for 实现一致。"""
    package = validate_skill(SKILL_DIR)
    assert "80 × 1.4" in package.instructions
    assert "8000" in package.instructions

    for minutes, expected in ((15, 1680), (25, 2800), (40, 4480), (5, 560)):
        assert radius_for(minutes) == expected, f"{minutes} 分钟的半径应为 {expected}"


def test_name_must_match_directory(tmp_path):
    pkg = tmp_path / "some-dir"
    pkg.mkdir()
    (pkg / "SKILL.md").write_text(
        "---\nname: other-name\ndescription: d\n---\nbody\n", encoding="utf-8"
    )
    with pytest.raises(SkillValidationError, match="must match package directory name"):
        validate_skill(pkg)


def test_description_required(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "SKILL.md").write_text("---\nname: pkg\n---\nbody\n", encoding="utf-8")
    with pytest.raises(SkillValidationError, match="description"):
        validate_skill(pkg)


# ----------------------------------------------------------------------
# 需求解析
# ----------------------------------------------------------------------
def test_parse_request_extracts_all_constraints():
    request = (
        "我在杭州武林广场地铁站（120.161800,30.274500），想找一家咖啡馆，"
        "步行不超过 15 分钟，推荐最多 3 家，优先近一点的。"
    )
    parsed = parse_request(request)
    assert parsed.origin == "120.161800,30.274500"
    assert parsed.typecode_prefix == "0505"
    assert parsed.max_minutes == 15
    assert parsed.max_count == 3
    assert parsed.prefer_nearest is True


def test_parse_request_handles_hours_and_counts():
    parsed = parse_request("我在北京（116.397500,39.901000），找公园，步行半小时内，推荐 2 家")
    assert parsed.max_minutes == 30
    assert parsed.max_count == 2


def test_parse_request_without_origin_leaves_origin_empty():
    parsed = parse_request("帮我找找附近有什么好玩的")
    assert parsed.origin == ""
    assert parsed.typecode_prefix == ""


def test_parse_request_detects_non_nearest_preference():
    parsed = parse_request("我在上海（121.473700,31.230400），找餐厅，优先评分高")
    assert parsed.prefer_nearest is False


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [(5, 560), (10, 1120), (15, 1680), (20, 2240), (30, 3360), (60, 6720), (120, 8000)],
)
def test_radius_for_clamped_to_api_bounds(minutes, expected):
    assert radius_for(minutes) == expected


# ----------------------------------------------------------------------
# 答案表格解析
# ----------------------------------------------------------------------
def test_parse_answer_table_extracts_rows():
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 620 米 | 约 8 分钟 | 余量充足 |\n"
        "| 2 | 漫咖啡 | 延安路 2 号 | 1.2 公里 | 约 15 分钟 | 商圈内 |\n"
    )
    rows = parse_answer_table(answer)
    assert len(rows) == 2
    assert rows[0].name == "星巴克（武林店）"
    assert rows[0].distance_meters() == 620
    assert rows[0].duration_minutes() == 8
    assert rows[1].distance_meters() == 1200
    assert rows[1].duration_minutes() == 15


def test_parse_answer_table_tolerates_swapped_columns():
    answer = (
        "| 名称 | 地址 | 步行时间 | 步行距离 |\n"
        "|---|---|---|---|\n"
        "| A 点 | XX 路 | 约 9 分钟 | 700 米 |\n"
    )
    rows = parse_answer_table(answer)
    assert rows[0].duration_minutes() == 9
    assert rows[0].distance_meters() == 700


# ----------------------------------------------------------------------
# 轨迹复算与规则校验
# ----------------------------------------------------------------------
@pytest.fixture
def sample_trace():
    return [
        {
            "tool": "maps_around_search",
            "params": {"location": "120.161800,30.274500", "radius": "1700", "keywords": "咖啡"},
            "ok": True,
            "result": {
                "pois": [
                    {"id": "P1", "name": "星巴克（武林店）", "address": "体育场路 1 号", "typecode": "050501"},
                    {"id": "P2", "name": "漫咖啡", "address": "延安路 2 号", "typecode": "050500"},
                    {"id": "P3", "name": "全家便利店", "address": "武林路 3 号", "typecode": "060200"},
                ]
            },
            "error": "",
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P1"},
            "ok": True,
            "result": {"id": "P1", "name": "星巴克（武林店）", "location": "120.162000,30.275000", "biz_ext": {}},
            "error": "",
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P2"},
            "ok": True,
            "result": {"id": "P2", "name": "漫咖啡", "location": "120.170000,30.280000", "biz_ext": {}},
            "error": "",
        },
        {
            "tool": "maps_direction_walking",
            "params": {"origin": "120.161800,30.274500", "destination": "120.162000,30.275000"},
            "ok": True,
            "result": {
                "route": {
                    "origin": "120.161800,30.274500",
                    "destination": "120.162000,30.275000",
                    "paths": [{"distance": 620, "duration": 480, "steps": []}],
                }
            },
            "error": "",
        },
        {
            "tool": "maps_direction_walking",
            "params": {"origin": "120.161800,30.274500", "destination": "120.170000,30.280000"},
            "ok": True,
            "result": {
                "route": {
                    "origin": "120.161800,30.274500",
                    "destination": "120.170000,30.280000",
                    "paths": [{"distance": 1500, "duration": 1200, "steps": []}],
                }
            },
            "error": "",
        },
    ]


def test_trace_facts_index_pois_and_walks(sample_trace):
    facts = build_trace_facts(sample_trace)
    assert facts.around_calls == 1
    assert facts.detail_calls == 2
    assert facts.walk_calls == 2
    assert facts.route_calls == 2
    assert facts.route_tools_used == {"maps_direction_walking"}
    assert facts.walk_for("P1") == {"distance": 620, "duration": 480, "mode": "walking"}
    assert facts.poi_by_id("P3")["typecode"] == "060200"


def test_evaluate_rules_passes_clean_answer(sample_trace):
    parsed = parse_request(
        "我在杭州（120.161800,30.274500），找咖啡馆，步行 15 分钟内，推荐 2 家，优先近一点"
    )
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 620 米 | 约 8 分钟 | 步行 8 分钟，余量充足 |\n"
        "| 2 | 漫咖啡 | 延安路 2 号 | 1.5 公里 | 约 20 分钟 | 商圈内 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    assert result.authenticity_score == 1.0
    # 漫咖啡 20 分钟超过 15 分钟上限，需求满足分应被扣
    assert result.requirement_score < 1.0
    failed = [c for c in result.checks if not c["passed"]]
    assert any("步行时间上限" in c["check"] for c in failed)


def test_evaluate_rules_detects_fabricated_poi(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找咖啡馆，步行 15 分钟内，推荐 1 家")
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 不存在的咖啡店 | 某路 9 号 | 300 米 | 约 4 分钟 | 很近 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    assert result.authenticity_score < 1.0
    failed = [c for c in result.checks if not c["passed"]]
    assert any("地点真实性" in c["check"] for c in failed)


def test_evaluate_rules_detects_inconsistent_walking_data(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找咖啡馆，步行 15 分钟内，推荐 1 家")
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 5 公里 | 约 60 分钟 | 很近 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert any("步行数据一致性" in c["check"] for c in failed)


def test_evaluate_rules_flags_fabricated_attributes(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找安静的咖啡馆，步行 15 分钟内，推荐 1 家")
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 620 米 | 约 8 分钟 | 环境非常安静，几乎没人排队 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert any("未编造无依据信息" in c["check"] for c in failed)


def test_evaluate_rules_accepts_unverified_label(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找安静的咖啡馆，步行 15 分钟内，推荐 1 家")
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 620 米 | 约 8 分钟 | 步行 8 分钟；安静程度未核实 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert not any("未编造无依据信息" in c["check"] for c in failed)


def test_evaluate_rules_no_result_case_not_penalised(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找美术馆，步行 3 分钟内，推荐 3 家")
    answer = (
        "以起点 120.161800,30.274500 为中心，在 3 分钟步行范围内未找到符合条件的「美术馆」。\n\n"
        "建议：可以适当放宽步行时间上限，或换一个更宽泛的关键词再试一次。"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    assert result.authenticity_score == 1.0
    assert result.requirement_score == 1.0


def test_evaluate_requires_explanation_when_count_short(sample_trace):
    parsed = parse_request("我在杭州（120.161800,30.274500），找咖啡馆，步行 15 分钟内，推荐 3 家")
    answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（武林店） | 体育场路 1 号 | 620 米 | 约 8 分钟 | 步行 8 分钟 |\n"
    )
    result = evaluate_rules(answer, parsed, sample_trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert any("结果不足时如实说明" in c["check"] for c in failed)


# ----------------------------------------------------------------------
# 总分权重
# ----------------------------------------------------------------------
def test_compute_total_uses_official_weights():
    assert compute_total(1.0, 1.0, 1.0, 1.0, max_points=20) == pytest.approx(20.0)
    assert compute_total(1.0, 0.0, 0.0, 0.0, max_points=20) == pytest.approx(8.0)
    assert compute_total(0.0, 1.0, 0.0, 0.0, max_points=20) == pytest.approx(6.0)
    assert compute_total(0.0, 0.0, 1.0, 0.0, max_points=20) == pytest.approx(4.0)
    assert compute_total(0.0, 0.0, 0.0, 1.0, max_points=20) == pytest.approx(2.0)
