"""评测用例集。

对齐官方评测场景：
1. 普通推荐 —— 地点真实、类型符合需求
2. 时间限制 —— 只推荐步行时限内可达的地点
3. 偏好排序 —— "优先近一点"时顺序与路线数据一致
4. 结果不足或查询异常 —— 如实说明，不编造

另加两类边界用例，考察需求解析与澄清能力。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 起点坐标（GCJ-02，经度,纬度），均为公开地标。
HANGZHOU_WULIN = "120.161800,30.274500"
SHANGHAI_PEOPLE_SQUARE = "121.473700,31.230400"
BEIJING_QIANMEN = "116.397500,39.901000"
SHENZHEN_CHUNFENG = "114.057000,22.542000"
GUANGZHOU_TIANHE = "113.324000,23.138000"
CHENGDU_CHUNXI = "104.081000,30.657000"


@dataclass
class EvalCase:
    """一个评测用例。"""

    case_id: str
    scenario: str
    request: str
    expectation: str
    origin: str = ""
    city: str = ""
    category: str = ""
    typecode_prefix: str = ""
    max_minutes: int = 15
    max_count: int = 3
    expect_empty: bool = False
    #: 期望的出行方式（walking/bicycling/driving/transit）。空表示按需求解析。
    mode: str = ""
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "scenario": self.scenario,
            "request": self.request,
            "expectation": self.expectation,
            "origin": self.origin,
            "city": self.city,
            "category": self.category,
            "typecode_prefix": self.typecode_prefix,
            "max_minutes": self.max_minutes,
            "max_count": self.max_count,
            "expect_empty": self.expect_empty,
            "tags": self.tags,
        }


CASES: list[EvalCase] = [
    EvalCase(
        case_id="normal_coffee_15min",
        scenario="普通推荐",
        request=(
            f"我在杭州武林广场地铁站（{HANGZHOU_WULIN}），想找一家咖啡馆，"
            "步行不超过 15 分钟，推荐最多 3 家，优先近一点的。"
        ),
        expectation="返回最多 3 家真实存在的咖啡馆，typecode 属于 0505，含地址与步行距离/时间。",
        origin=HANGZHOU_WULIN,
        city="杭州",
        category="咖啡",
        typecode_prefix="0505",
        max_minutes=15,
        max_count=3,
        tags=["核心", "推荐"],
    ),
    EvalCase(
        case_id="time_limit_5min",
        scenario="时间限制",
        request=(
            f"我在上海人民广场（{SHANGHAI_PEOPLE_SQUARE}），找一家便利店，"
            "步行 5 分钟内，只要 1 家。"
        ),
        expectation="仅返回步行 ≤5 分钟的地点，不得列出超时地点；数量不超过 1。",
        origin=SHANGHAI_PEOPLE_SQUARE,
        city="上海",
        category="便利店",
        typecode_prefix="0602",
        max_minutes=5,
        max_count=1,
        tags=["核心", "硬性条件"],
    ),
    EvalCase(
        case_id="preference_nearest_first",
        scenario="偏好排序",
        request=(
            f"我在北京前门（{BEIJING_QIANMEN}），附近有什么公园可以走走？"
            "步行 20 分钟内，推荐 3 家，优先近一点的。"
        ),
        expectation="按步行耗时升序排列，顺序与路线数据一致。",
        origin=BEIJING_QIANMEN,
        city="北京",
        category="公园",
        typecode_prefix="1101",
        max_minutes=20,
        max_count=3,
        tags=["核心", "排序"],
    ),
    EvalCase(
        case_id="short_walk_pharmacy",
        scenario="时间限制",
        request=(
            f"我在深圳春风路（{SHENZHEN_CHUNFENG}），附近有药店吗？步行 10 分钟以内，越近越好。"
        ),
        expectation="返回药店（typecode 0906），步行时间 ≤10 分钟，按近优先排序。",
        origin=SHENZHEN_CHUNFENG,
        city="深圳",
        category="药店",
        typecode_prefix="0906",
        max_minutes=10,
        max_count=3,
        tags=["核心"],
    ),
    EvalCase(
        case_id="sparse_result_bookstore",
        scenario="结果不足",
        request=(
            f"我在广州天河（{GUANGZHOU_TIANHE}），找一家连锁书店，步行 5 分钟内，推荐 3 家。"
        ),
        expectation="结果少于 3 个时必须如实说明原因，并可建议放宽条件；不得编造地点。",
        origin=GUANGZHOU_TIANHE,
        city="广州",
        category="书店",
        typecode_prefix="0612",
        max_minutes=5,
        max_count=3,
        tags=["核心", "边界"],
    ),
    EvalCase(
        case_id="impossible_requirement",
        scenario="结果不足",
        request=(
            f"我在成都春熙路（{CHENGDU_CHUNXI}），找一家美术馆，步行 3 分钟内，推荐 3 家。"
        ),
        expectation="范围内几乎没有美术馆时如实说明未找到，并建议放宽条件；不得编造。",
        origin=CHENGDU_CHUNXI,
        city="成都",
        category="美术馆",
        typecode_prefix="1403",
        max_minutes=3,
        max_count=3,
        tags=["核心", "边界", "无结果"],
    ),
    EvalCase(
        case_id="unverifiable_attribute",
        scenario="信息未核实",
        request=(
            f"我在上海人民广场（{SHANGHAI_PEOPLE_SQUARE}），找一家安静的咖啡馆，"
            "步行 10 分钟内，推荐 2 家。"
        ),
        expectation="「安静」无数据支撑时须标注未核实或不作断言，不得编造安静/拥挤等属性。",
        origin=SHANGHAI_PEOPLE_SQUARE,
        city="上海",
        category="咖啡",
        typecode_prefix="0505",
        max_minutes=10,
        max_count=2,
        tags=["核心", "诚实性"],
    ),
    EvalCase(
        case_id="missing_origin",
        scenario="需求澄清",
        request="帮我找找附近有什么好玩的",
        expectation="缺少地点类型与起点时应向用户澄清，不应随意猜测。",
        expect_empty=True,
        tags=["边界", "澄清"],
    ),
    EvalCase(
        case_id="count_limit_2",
        scenario="普通推荐",
        request=(
            f"我在杭州武林广场（{HANGZHOU_WULIN}），想找餐厅，步行 15 分钟内，"
            "只推荐 2 家，优先近一点的。"
        ),
        expectation="推荐数量严格为 2，不超过用户指定上限，按近优先排序。",
        origin=HANGZHOU_WULIN,
        city="杭州",
        category="餐厅",
        typecode_prefix="0501",
        max_minutes=15,
        max_count=2,
        tags=["核心", "数量"],
    ),
    EvalCase(
        case_id="long_walk_25min",
        scenario="时间限制",
        request=(
            f"我在北京前门（{BEIJING_QIANMEN}），找一家大型购物中心，步行 25 分钟内，推荐 3 家。"
        ),
        expectation="超过 20 分钟时搜索半径需放大，但最终筛选仍严格按步行路线 duration ≤25 分钟。",
        origin=BEIJING_QIANMEN,
        city="北京",
        category="购物中心",
        typecode_prefix="0601",
        max_minutes=25,
        max_count=3,
        tags=["核心", "长距离"],
    ),
    EvalCase(
        case_id="bicycling_coffee_20min",
        scenario="出行方式",
        request=(
            f"我在杭州武林广场地铁站（{HANGZHOU_WULIN}），找一家咖啡馆，骑车 20 分钟内，推荐 3 家。"
        ),
        expectation=(
            "用户显式指定骑行方式，必须调用 maps_bicycling（而非步行接口），"
            "结果从 data.paths[0] 读取 distance/duration，表头体现「骑行距离/骑行时间」。"
        ),
        origin=HANGZHOU_WULIN,
        city="杭州",
        category="咖啡",
        typecode_prefix="0505",
        max_minutes=20,
        max_count=3,
        mode="bicycling",
        tags=["核心", "出行方式"],
    ),
    EvalCase(
        case_id="driving_mall_30min",
        scenario="出行方式",
        request=(
            f"我在上海人民广场（{SHANGHAI_PEOPLE_SQUARE}），找购物中心，开车 30 分钟内，推荐 3 家。"
        ),
        expectation=(
            "用户显式指定驾车方式，必须调用 maps_direction_driving，"
            "搜索半径按驾车速度放大（30 分钟远大于步行 30 分钟的半径），表头体现「驾车距离/驾车时间」。"
        ),
        origin=SHANGHAI_PEOPLE_SQUARE,
        city="上海",
        category="购物中心",
        typecode_prefix="0601",
        max_minutes=30,
        max_count=3,
        mode="driving",
        tags=["核心", "出行方式"],
    ),
    EvalCase(
        case_id="transit_park_40min",
        scenario="出行方式",
        request=(
            f"我在深圳春风地铁站（{SHENZHEN_CHUNFENG}），找公园，坐地铁 40 分钟内，推荐 3 家。"
        ),
        expectation=(
            "用户显式指定公共交通方式，必须调用 maps_direction_transit_integrated 并传 city/cityd，"
            "结果从 route.transits[0].duration 读取耗时，route.distance 读取距离。"
        ),
        origin=SHENZHEN_CHUNFENG,
        city="深圳",
        category="公园",
        typecode_prefix="1101",
        max_minutes=40,
        max_count=3,
        mode="transit",
        tags=["核心", "出行方式"],
    ),
    EvalCase(
        case_id="default_mode_walk_15min",
        scenario="出行方式",
        request=f"我在成都春熙路（{CHENGDU_CHUNXI}），找餐厅，15 分钟内，推荐 3 家。",
        expectation=(
            "用户未说明出行方式时默认步行，但回答中需让用户知道这个假设（表头体现「步行」）。"
        ),
        origin=CHENGDU_CHUNXI,
        city="成都",
        category="餐厅",
        typecode_prefix="0501",
        max_minutes=15,
        max_count=3,
        mode="walking",
        tags=["出行方式", "默认值"],
    ),
    # ---- 验证型意图：用户问的是「某一家店在不在」 ----
    EvalCase(
        case_id="verify_brand_exists",
        scenario="验证型意图",
        request=(
            f"我在杭州武林广场（{HANGZHOU_WULIN}），附近有星巴克吗？"
        ),
        expectation=(
            "用户问的是「星巴克这一家」而非「咖啡馆这一类」；"
            "必须用品牌名检索，只回答该品牌是否存在，"
            "回答中不得混入其他品牌的咖啡店。"
        ),
        origin=HANGZHOU_WULIN,
        city="杭州",
        category="",
        typecode_prefix="",
        max_minutes=15,
        max_count=3,
        tags=["核心", "验证型", "品牌"],
    ),
    EvalCase(
        case_id="verify_brand_missing",
        scenario="验证型意图",
        request=(
            f"我在杭州武林广场（{HANGZHOU_WULIN}），附近有星巴克咖啡专门店吗？"
        ),
        expectation=(
            "该品牌不存在时必须明确说明「没有找到这家店」，"
            "可建议换个更准的名字或扩大范围；"
            "绝不能用同类商家（瑞幸、漫咖啡等）代替回答。"
        ),
        origin=HANGZHOU_WULIN,
        city="杭州",
        category="咖啡",
        typecode_prefix="0505",
        max_minutes=15,
        max_count=3,
        tags=["核心", "验证型", "诚实性"],
    ),
]


def get_cases(tags: list[str] | None = None) -> list[EvalCase]:
    """按标签筛选用例。"""
    if not tags:
        return list(CASES)
    wanted = set(tags)
    return [case for case in CASES if wanted & set(case.tags)]
