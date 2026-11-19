"""出行方式相关测试：解析、路由分发、搜索半径、轨迹复算、规则校验。

这些用例确保「步行只是默认，不是硬编码假设」这一设计约束被测试覆盖。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gaode_skill.agent import (  # noqa: E402
    ReferenceExecutor,
    TravelMode,
    parse_request,
    radius_for,
)
from gaode_skill.evaluation import build_trace_facts, evaluate_rules  # noqa: E402
from gaode_skill.mock_amap import MockAmapClient, MockAmapConfig  # noqa: E402

HANGZHOU = "120.161800,30.274500"


# ----------------------------------------------------------------------
# 需求解析
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected", "explicit"),
    [
        ("找咖啡馆，步行 15 分钟", TravelMode.WALKING, True),
        ("找咖啡馆，走路 15 分钟", TravelMode.WALKING, True),
        ("找咖啡馆，骑车 15 分钟", TravelMode.BICYCLING, True),
        ("骑自行车 20 分钟内", TravelMode.BICYCLING, True),
        ("开车 30 分钟", TravelMode.DRIVING, True),
        ("驾车 30 分钟", TravelMode.DRIVING, True),
        ("自驾 30 分钟", TravelMode.DRIVING, True),
        ("坐地铁 40 分钟", TravelMode.TRANSIT, True),
        ("公交 40 分钟", TravelMode.TRANSIT, True),
        # 未说明出行方式 → 默认步行，但标记为非显式
        ("找咖啡馆，15 分钟内", TravelMode.WALKING, False),
        ("附近有咖啡馆吗", TravelMode.WALKING, False),
    ],
)
def test_parse_request_detects_mode(text, expected, explicit):
    parsed = parse_request(text)
    assert parsed.mode is expected
    assert parsed.mode_explicit is explicit


def test_parse_request_mode_ignores_unrelated_words():
    """「自行车」不应被「步行」的别名误伤——先匹配更具体的方式。"""
    parsed = parse_request("步行还是骑车？先看骑车的")
    assert parsed.mode is TravelMode.BICYCLING


@pytest.mark.parametrize(
    "text",
    [
        "我在杭州武林广场地铁站（120.161800,30.274500），想找一家咖啡馆，步行不超过 15 分钟",
        "我在地铁站找书店",
        "我在人民公园公交站旁边找药店",
    ],
)
def test_parse_request_ignores_transit_station_in_place_name(text):
    """「地铁站」「公交站」是**地点名**，不是出行方式声明。

    这是实际踩到的坑：官方示例需求里就有「我在杭州武林广场地铁站」，
    若不排除就会被判成公共交通方式，路径规划接口都调错。
    """
    parsed = parse_request(text)
    assert parsed.mode is TravelMode.WALKING, f"「地铁站」不应被判为公共交通：{parsed.mode}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("坐地铁 40 分钟", TravelMode.TRANSIT),
        ("坐公交 30 分钟", TravelMode.TRANSIT),
        ("公交 30 分钟能到吗", TravelMode.TRANSIT),
    ],
)
def test_parse_request_still_detects_explicit_transit(text, expected):
    """排除地点名后，真正的公共交通声明仍要能识别出来。"""
    parsed = parse_request(text)
    assert parsed.mode is expected
    assert parsed.mode_explicit is True


def test_parse_request_time_limit():
    assert parse_request("步行 15 分钟").max_minutes == 15
    assert parse_request("半小时内").max_minutes == 30
    assert parse_request("2 小时").max_minutes == 120
    assert parse_request("一刻钟").max_minutes == 15
    assert parse_request("没提时间").max_minutes == 15  # 默认


# ----------------------------------------------------------------------
# 搜索半径
# ----------------------------------------------------------------------
def test_radius_scales_with_mode():
    """同样 15 分钟，骑车/驾车的搜索半径应显著大于步行。"""
    walk = radius_for(15, TravelMode.WALKING)
    bike = radius_for(15, TravelMode.BICYCLING)
    drive = radius_for(15, TravelMode.DRIVING)
    assert walk < bike < drive


def test_radius_is_clamped():
    """半径必须有上下界，避免极端时间上限导致接口参数异常。"""
    assert radius_for(1, TravelMode.WALKING) >= 200
    assert radius_for(9999, TravelMode.DRIVING) <= 8000


# ----------------------------------------------------------------------
# 路由分发：不同出行方式 → 不同工具
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected_tool"),
    [
        ("步行 15 分钟", "maps_direction_walking"),
        ("骑车 15 分钟", "maps_bicycling"),
        ("开车 15 分钟", "maps_direction_driving"),
        ("坐公交 15 分钟", "maps_direction_transit_integrated"),
    ],
)
def test_executor_dispatches_to_matching_route_tool(text, expected_tool):
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，{text}，推荐 3 家"
    client = MockAmapClient()
    ReferenceExecutor(client).run(request)

    tools = [call["tool"] for call in client.trace()]
    assert expected_tool in tools
    # 只应使用一种路径规划接口
    route_tools = [t for t in tools if "direction" in t or t == "maps_bicycling"]
    assert set(route_tools) == {expected_tool}


def test_transit_route_passes_city_parameters():
    """公交跨城场景必须传 city / cityd。"""
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，坐公交 30 分钟，推荐 3 家"
    client = MockAmapClient()
    ReferenceExecutor(client).run(request)

    transit_calls = [c for c in client.trace() if c["tool"] == "maps_direction_transit_integrated"]
    assert transit_calls
    assert "city" in transit_calls[0]["params"]
    assert "cityd" in transit_calls[0]["params"]


# ----------------------------------------------------------------------
# 轨迹复算：四种异构返回结构
# ----------------------------------------------------------------------
def test_trace_facts_handles_bicycling_v4_shape():
    """骑行接口的数据挂在 data 下，不是 route 下——最容易写错的地方。"""
    trace = [
        {
            "tool": "maps_around_search",
            "params": {},
            "ok": True,
            "result": {"pois": [{"id": "P1", "name": "A", "address": "x", "typecode": "050500"}]},
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P1"},
            "ok": True,
            "result": {"id": "P1", "location": "120.170000,30.280000"},
        },
        {
            "tool": "maps_bicycling",
            "params": {},
            "ok": True,
            "result": {
                "data": {
                    "destination": "120.170000,30.280000",
                    "paths": [{"distance": 900, "duration": 220}],
                }
            },
        },
    ]
    facts = build_trace_facts(trace)
    assert facts.route_calls == 1
    assert facts.route_tools_used == {"maps_bicycling"}
    assert facts.walk_for("P1") == {"distance": 900, "duration": 220, "mode": "bicycling"}


def test_trace_facts_handles_transit_shape():
    """公交接口用 route.distance + transits[].duration，不是 paths。"""
    trace = [
        {
            "tool": "maps_around_search",
            "params": {},
            "ok": True,
            "result": {"pois": [{"id": "P1", "name": "A", "address": "x", "typecode": "050500"}]},
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P1"},
            "ok": True,
            "result": {"id": "P1", "location": "120.170000,30.280000"},
        },
        {
            "tool": "maps_direction_transit_integrated",
            "params": {},
            "ok": True,
            "result": {
                "route": {
                    "destination": "120.170000,30.280000",
                    "distance": 3000,
                    "transits": [{"duration": 420, "segments": []}],
                }
            },
        },
    ]
    facts = build_trace_facts(trace)
    assert facts.walk_for("P1") == {"distance": 3000, "duration": 420, "mode": "transit"}


# ----------------------------------------------------------------------
# 规则校验：出行方式必须与接口匹配
# ----------------------------------------------------------------------
def test_evaluate_rules_flags_wrong_route_tool_for_explicit_mode():
    """用户要求骑车，但轨迹里用的是步行接口 → 需求不满足。"""
    parsed = parse_request(f"我在杭州（{HANGZHOU}），找咖啡馆，骑车 15 分钟，推荐 1 家")
    trace = [
        {
            "tool": "maps_around_search",
            "params": {},
            "ok": True,
            "result": {"pois": [{"id": "P1", "name": "星巴克", "address": "x", "typecode": "050500"}]},
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P1"},
            "ok": True,
            "result": {"id": "P1", "name": "星巴克", "location": "120.170000,30.280000"},
        },
        {
            "tool": "maps_direction_walking",
            "params": {},
            "ok": True,
            "result": {
                "route": {
                    "destination": "120.170000,30.280000",
                    "paths": [{"distance": 620, "duration": 480}],
                }
            },
        },
    ]
    answer = (
        "| # | 名称 | 地址 | 骑行距离 | 骑行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克 | 体育场路 1 号 | 620 米 | 约 8 分钟 | 很快 |\n"
    )
    result = evaluate_rules(answer, parsed, trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert any("出行方式" in c["check"] for c in failed)


def test_evaluate_rules_accepts_matching_route_tool():
    parsed = parse_request(f"我在杭州（{HANGZHOU}），找咖啡馆，骑车 15 分钟，推荐 1 家")
    trace = [
        {
            "tool": "maps_around_search",
            "params": {},
            "ok": True,
            "result": {"pois": [{"id": "P1", "name": "星巴克", "address": "x", "typecode": "050500"}]},
        },
        {
            "tool": "maps_search_detail",
            "params": {"id": "P1"},
            "ok": True,
            "result": {"id": "P1", "name": "星巴克", "location": "120.170000,30.280000"},
        },
        {
            "tool": "maps_bicycling",
            "params": {},
            "ok": True,
            "result": {
                "data": {
                    "destination": "120.170000,30.280000",
                    "paths": [{"distance": 620, "duration": 150}],
                }
            },
        },
    ]
    answer = (
        "| # | 名称 | 地址 | 骑行距离 | 骑行时间 | 推荐理由 |\n"
        "|---|------|------|---------|---------|---------|\n"
        "| 1 | 星巴克 | 体育场路 1 号 | 620 米 | 约 3 分钟 | 很快 |\n"
    )
    result = evaluate_rules(answer, parsed, trace)
    failed = [c for c in result.checks if not c["passed"]]
    assert not failed, failed


# ----------------------------------------------------------------------
# 输出格式：表头需体现出行方式
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected_header"),
    [
        ("步行 15 分钟", "步行距离"),
        ("骑车 15 分钟", "骑行距离"),
        ("开车 15 分钟", "驾车距离"),
        ("坐公交 15 分钟", "公共交通距离"),
    ],
)
def test_answer_header_reflects_mode(text, expected_header):
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，{text}，推荐 3 家"
    client = MockAmapClient()
    result = ReferenceExecutor(client).run(request)
    assert expected_header in result.answer
    assert "分钟" in result.answer


def test_default_mode_is_walking_without_explicit_instruction():
    request = f"我在杭州（{HANGZHOU}），找咖啡馆，15 分钟内，推荐 3 家"
    client = MockAmapClient()
    result = ReferenceExecutor(client).run(request)
    tools = [call["tool"] for call in client.trace()]
    assert "maps_direction_walking" in tools
    assert "步行距离" in result.answer


# ----------------------------------------------------------------------
# 边界场景
# ----------------------------------------------------------------------
def test_mock_route_failure_yields_no_result():
    client = MockAmapClient(MockAmapConfig(fail_routes=True))
    result = ReferenceExecutor(client).run(f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟，推荐 3 家")
    assert result.status == "no_result"
    assert any("路线查询失败" in note for note in result.notes)
    assert "未找到" in result.answer
