"""Mock 模式下的端到端流水线测试：验证 Skill 流程 + 轨迹复算 + 规则校验。

这些测试不依赖网络，可在 CI 中直接运行。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gaode_skill.agent import ReferenceExecutor, parse_request  # noqa: E402
from gaode_skill.evaluation import evaluate_rules, parse_answer_table  # noqa: E402
from gaode_skill.mock_amap import MockAmapClient, MockAmapConfig  # noqa: E402

HANGZHOU = "120.161800,30.274500"


def _run(request: str, config: MockAmapConfig | None = None):
    client = MockAmapClient(config)
    result = ReferenceExecutor(client).run(request)
    return client, result


def test_reference_executor_returns_ordered_candidates():
    request = (
        f"我在杭州武林广场地铁站（{HANGZHOU}），想找一家咖啡馆，"
        "步行不超过 15 分钟，推荐最多 3 家，优先近一点的。"
    )
    client, result = _run(request)
    assert result.status == "ok"
    assert len(result.candidates) == 3

    durations = [c["walk_duration"] for c in result.candidates]
    assert durations == sorted(durations), "必须按步行耗时升序"

    rows = parse_answer_table(result.answer)
    assert len(rows) == 3
    assert rows[0].distance_meters() is not None
    assert rows[0].duration_minutes() is not None


def test_reference_executor_calls_detail_before_walking():
    """回归：搜索结果不含坐标，必须先查详情再规划路线。

    并发后"详情调用紧邻路线调用"不再是保证（同一阶段的调用是并发的），
    真正必须成立的不变式是**阶段顺序**：
    所有详情查询都发生在所有路径规划之前 —— 因为路径规划需要详情里的坐标。
    """
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"
    client, result = _run(request)

    tools = [call["tool"] for call in client.trace()]
    assert tools[0] == "maps_around_search"
    assert "maps_search_detail" in tools
    assert "maps_direction_walking" in tools
    # 每个进入推荐的候选都必须有详情与路线调用
    detail_calls = [t for t in tools if t == "maps_search_detail"]
    walk_calls = [t for t in tools if t == "maps_direction_walking"]
    assert len(detail_calls) == len(walk_calls)
    assert len(detail_calls) >= len(result.candidates)
    # 阶段顺序：最后一次详情调用必须早于第一次路径规划调用
    last_detail = max(i for i, t in enumerate(tools) if t == "maps_search_detail")
    first_walk = min(i for i, t in enumerate(tools) if t == "maps_direction_walking")
    assert last_detail < first_walk, "必须先批量查完详情，才能开始路径规划（坐标来自详情）"


def test_reference_executor_filters_by_typecode():
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"
    _, result = _run(request)
    assert result.candidates
    assert all(c["typecode"].startswith("0505") for c in result.candidates)


def test_reference_executor_filters_by_walking_limit():
    """步行时长放大后，超出上限的候选必须被剔除。"""
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 5 分钟内，推荐 3 家"
    _, result = _run(request, MockAmapConfig(duration_scale=6.0))
    limit = 5 * 60
    assert all(c["walk_duration"] <= limit for c in result.candidates)


def test_reference_executor_handles_empty_result():
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"
    _, result = _run(request, MockAmapConfig(empty=True))
    assert result.status == "no_result"
    assert "未找到" in result.answer
    assert "建议" in result.answer


def test_reference_executor_handles_route_failure():
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"
    _, result = _run(request, MockAmapConfig(fail_routes=True))
    assert result.status == "no_result"
    assert any("路线查询失败" in note for note in result.notes)


def test_reference_executor_requests_clarification_without_origin():
    request = "帮我找找附近有什么好玩的"
    _, result = _run(request)
    assert result.status == "needs_clarification"
    assert "请提供" in result.answer


def test_evaluation_scores_clean_run_high():
    request = (
        f"我在杭州武林广场地铁站（{HANGZHOU}），想找一家咖啡馆，"
        "步行不超过 15 分钟，推荐最多 3 家，优先近一点的。"
    )
    client, result = _run(request)
    parsed = parse_request(request)
    rules = evaluate_rules(result.answer, parsed, client.trace())
    assert rules.authenticity_score == 1.0
    assert rules.requirement_score == 1.0


def test_evaluation_detects_over_time_candidate():
    """构造一个超时的回答，规则校验必须扣分。"""
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 5 分钟内，推荐 3 家"
    client, result = _run(request, MockAmapConfig(duration_scale=6.0))
    parsed = parse_request(request)

    # 伪造一个把超时地点写成合格的回答（声称 3 分钟，实则路线 40+ 分钟）
    bad_answer = (
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克（杭州店） | 杭州市示例路 1 号 | 5000 米 | 约 30 分钟 | 很快 |\n"
    )
    rules = evaluate_rules(bad_answer, parsed, client.trace())
    failed = [c for c in rules.checks if not c["passed"]]
    assert any("步行时间上限" in c["check"] for c in failed)
    assert rules.requirement_score < 1.0


def test_evaluation_no_result_case_is_not_penalised():
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"
    client, result = _run(request, MockAmapConfig(empty=True))
    parsed = parse_request(request)
    rules = evaluate_rules(result.answer, parsed, client.trace())
    assert rules.authenticity_score == 1.0
    assert rules.requirement_score == 1.0
