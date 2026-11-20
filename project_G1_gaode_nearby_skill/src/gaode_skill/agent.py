"""工具定义与调度：把 SKILL.md 的流程跑在真实高德 MCP 契约之上。

本模块提供两种执行器：

* :class:`SkillAgent` —— 由 LLM 读取 SKILL.md 指令后自主决定工具调用顺序，
  贴近评测平台的实际行为。
* :class:`ReferenceExecutor` —— 确定性流程实现（解析 → 周边搜索 → 详情
  → 路径规划 → 筛选排序 → 渲染），用于回归测试与基线对照。

两者共用同一套工具 schema，因此产出的调用轨迹可直接比对。

## 关于出行方式

赛题示例用的是「步行 15 分钟」，但**步行只是出行方式之一，不是产品假设**。
本模块把「可达性」抽象成 :class:`TravelMode`：

* 出行方式由用户需求解析得出（默认步行，因为周边探索场景下最常见）
* 每种方式对应一个高德路径规划接口，返回结构互不相同，由
  :func:`gaode_skill.amap_client._normalize_route` 归一化
* 时间上限 → 搜索半径的换算系数按方式变化（步速慢、骑车快、驾车更快）
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .amap_client import AmapClient, AmapError, RouteResult
from .llm import ChatLLM, ToolSpec

# ----------------------------------------------------------------------
# 出行方式
# ----------------------------------------------------------------------
class TravelMode(str, Enum):
    """出行方式。每种方式绑定一个高德路径规划工具与一组展示文案。"""

    WALKING = "walking"
    BICYCLING = "bicycling"
    DRIVING = "driving"
    TRANSIT = "transit"

    @property
    def tool_name(self) -> str:
        return {
            TravelMode.WALKING: "maps_direction_walking",
            TravelMode.BICYCLING: "maps_bicycling",
            TravelMode.DRIVING: "maps_direction_driving",
            TravelMode.TRANSIT: "maps_direction_transit_integrated",
        }[self]

    @property
    def label(self) -> str:
        """中文展示名，用于表格列头。"""
        return {
            TravelMode.WALKING: "步行",
            TravelMode.BICYCLING: "骑行",
            TravelMode.DRIVING: "驾车",
            TravelMode.TRANSIT: "公共交通",
        }[self]

    @property
    def distance_label(self) -> str:
        """距离列的表头文案。"""
        return {
            TravelMode.WALKING: "步行距离",
            TravelMode.BICYCLING: "骑行距离",
            TravelMode.DRIVING: "驾车距离",
            TravelMode.TRANSIT: "公共交通距离",
        }[self]

    @property
    def time_label(self) -> str:
        """耗时列的表头文案。"""
        return {
            TravelMode.WALKING: "步行时间",
            TravelMode.BICYCLING: "骑行时间",
            TravelMode.DRIVING: "驾车时间",
            TravelMode.TRANSIT: "公共交通时间",
        }[self]

    @property
    def speed_meters_per_minute(self) -> float:
        """典型速度（米/分钟），用于把时间上限换算成搜索半径。

        取值偏保守，宁可少召回也不能漏掉远距离但高速可达的地点。
        """
        return {
            TravelMode.WALKING: 80.0,
            TravelMode.BICYCLING: 250.0,
            TravelMode.DRIVING: 400.0,
            # 公共交通含候车与换乘，按 250 米/分钟折算等效直线距离
            TravelMode.TRANSIT: 250.0,
        }[self]

    @property
    def detour_factor(self) -> float:
        """绕路系数：实际路径距离 / 直线距离。"""
        return {
            TravelMode.WALKING: 1.4,
            TravelMode.BICYCLING: 1.3,
            TravelMode.DRIVING: 1.5,
            TravelMode.TRANSIT: 1.6,
        }[self]


#: 出行方式的中文别名 → 枚举。
#:
#: 匹配顺序即优先级：**先匹配更具体的方式**（骑行/驾车/公交），最后才是步行。
#: 否则「步行还是骑车？」这类同时出现两种方式的句子，会被排在最前的
#: 「步行」截胡。

MODE_ALIASES: list[tuple[str, TravelMode]] = [
    ("骑", TravelMode.BICYCLING),
    ("自行车", TravelMode.BICYCLING),
    ("单车", TravelMode.BICYCLING),
    ("骑车", TravelMode.BICYCLING),
    ("骑行", TravelMode.BICYCLING),
    ("开车", TravelMode.DRIVING),
    ("驾车", TravelMode.DRIVING),
    ("自驾", TravelMode.DRIVING),
    ("打车", TravelMode.DRIVING),
    ("公交", TravelMode.TRANSIT),
    ("地铁", TravelMode.TRANSIT),
    ("公共交通", TravelMode.TRANSIT),
    ("坐车", TravelMode.TRANSIT),
    ("步行", TravelMode.WALKING),
    ("走路", TravelMode.WALKING),
    ("徒步", TravelMode.WALKING),
    ("走过去", TravelMode.WALKING),
]


# ----------------------------------------------------------------------
# 工具 schema（与官方 MCP Server 一致）
# ----------------------------------------------------------------------
TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="maps_around_search",
        description=(
            "周边搜，根据用户传入关键词以及坐标location，搜索出radius半径范围内的POI。"
            "返回的POI只包含 id/name/address/typecode，不含坐标；如需坐标需再调用 "
            "maps_search_detail。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "中心点经度纬度，格式为 经度,纬度"},
                "radius": {"type": "string", "description": "搜索半径，单位米，取值 0-50000"},
                "keywords": {"type": "string", "description": "搜索关键词"},
            },
            "required": ["location"],
        },
    ),
    ToolSpec(
        name="maps_text_search",
        description="关键词搜，根据用户传入关键词搜索相关POI，可限定city。返回POI不含坐标。",
        parameters={
            "type": "object",
            "properties": {
                "keywords": {"type": "string", "description": "搜索关键词"},
                "city": {"type": "string", "description": "查询城市，如 杭州"},
            },
            "required": ["keywords"],
        },
    ),
    ToolSpec(
        name="maps_search_detail",
        description="查询关键词搜或周边搜获取到的POI ID的详细信息，返回坐标location与营业信息。",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string", "description": "POI ID"}},
            "required": ["id"],
        },
    ),
    ToolSpec(
        name="maps_direction_walking",
        description=(
            "步行路径规划，根据输入起点终点经纬度坐标规划100km以内的步行通勤方案。"
            "返回 route.paths[]，其中 distance 单位为米，duration 单位为秒。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "出发点经纬度，格式为 经度,纬度"},
                "destination": {"type": "string", "description": "目的地经纬度，格式为 经度,纬度"},
            },
            "required": ["origin", "destination"],
        },
    ),
    ToolSpec(
        name="maps_bicycling",
        description=(
            "骑行路径规划，根据输入起点终点经纬度坐标规划500km以内的骑行通勤方案，会考虑"
            "天桥、单行线、封路等情况。返回 data.paths[]，distance 单位为米，duration 单位为秒。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "出发点经纬度，格式为 经度,纬度"},
                "destination": {"type": "string", "description": "目的地经纬度，格式为 经度,纬度"},
            },
            "required": ["origin", "destination"],
        },
    ),
    ToolSpec(
        name="maps_direction_driving",
        description=(
            "驾车路径规划，根据输入起点终点经纬度坐标规划以小客车、轿车通勤出行的方案。"
            "返回 route.paths[]，distance 单位为米，duration 单位为秒。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "出发点经纬度，格式为 经度,纬度"},
                "destination": {"type": "string", "description": "目的地经纬度，格式为 经度,纬度"},
            },
            "required": ["origin", "destination"],
        },
    ),
    ToolSpec(
        name="maps_direction_transit_integrated",
        description=(
            "公共交通路径规划，综合火车、公交、地铁等方式。跨城场景必须传起点城市city与"
            "终点城市cityd。返回 route.transits[] 与 route.distance（米），transit.duration 单位为秒。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "出发点经纬度，格式为 经度,纬度"},
                "destination": {"type": "string", "description": "目的地经纬度，格式为 经度,纬度"},
                "city": {"type": "string", "description": "公共交通规划起点城市"},
                "cityd": {"type": "string", "description": "公共交通规划终点城市"},
            },
            "required": ["origin", "destination"],
        },
    ),
    ToolSpec(
        name="maps_geo",
        description="地理编码，把地址转换为经纬度坐标。",
        parameters={
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "待解析地址"},
                "city": {"type": "string", "description": "查询城市"},
            },
            "required": ["address"],
        },
    ),
]

TOOL_BY_NAME = {spec.name: spec for spec in TOOL_SPECS}


class ToolDispatcher:
    """把工具名与参数路由到 :class:`AmapClient`。"""

    def __init__(self, client: AmapClient) -> None:
        self.client = client

    def dispatch(self, name: str, arguments: dict[str, Any]) -> str:
        """执行一次工具调用，返回给模型看的文本内容。

        失败时返回 ``{"error": ...}`` 形态的 JSON，而不是抛异常——
        这样模型有机会如实说明失败原因，而不是被 harness 打断。
        """
        try:
            if name == "maps_around_search":
                pois = self.client.around_search(
                    location=arguments.get("location", ""),
                    radius=str(arguments.get("radius", "1000")),
                    keywords=arguments.get("keywords", ""),
                )
                return json.dumps({"pois": [p.to_dict() for p in pois]}, ensure_ascii=False)

            if name == "maps_text_search":
                pois = self.client.text_search(
                    keywords=arguments.get("keywords", ""),
                    city=arguments.get("city", ""),
                )
                return json.dumps({"pois": [p.to_dict() for p in pois]}, ensure_ascii=False)

            if name == "maps_search_detail":
                detail = self.client.search_detail(arguments.get("id", ""))
                return json.dumps(detail.to_dict(), ensure_ascii=False)

            if name == "maps_direction_walking":
                route = self.client.direction_walking(
                    origin=arguments.get("origin", ""),
                    destination=arguments.get("destination", ""),
                )
                return json.dumps({"route": {"paths": [route.to_dict()]}}, ensure_ascii=False)

            if name == "maps_bicycling":
                route = self.client.direction_bicycling(
                    origin=arguments.get("origin", ""),
                    destination=arguments.get("destination", ""),
                )
                return json.dumps({"data": {"paths": [route.to_dict()]}}, ensure_ascii=False)

            if name == "maps_direction_driving":
                route = self.client.direction_driving(
                    origin=arguments.get("origin", ""),
                    destination=arguments.get("destination", ""),
                )
                return json.dumps({"route": {"paths": [route.to_dict()]}}, ensure_ascii=False)

            if name == "maps_direction_transit_integrated":
                route = self.client.direction_transit(
                    origin=arguments.get("origin", ""),
                    destination=arguments.get("destination", ""),
                    city=arguments.get("city", ""),
                    cityd=arguments.get("cityd", ""),
                )
                return json.dumps(
                    {
                        "route": {
                            "distance": route.distance,
                            "transits": [{"duration": route.duration, "segments": route.segments}],
                        }
                    },
                    ensure_ascii=False,
                )

            if name == "maps_geo":
                location = self.client.geo(
                    address=arguments.get("address", ""),
                    city=arguments.get("city", ""),
                )
                return json.dumps({"location": location}, ensure_ascii=False)

            return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)
        except AmapError as exc:
            return json.dumps(
                {"error": str(exc), "infocode": exc.infocode},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001 - harness 不应因单次工具异常中断
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


# ----------------------------------------------------------------------
# 需求解析
# ----------------------------------------------------------------------
_MINUTES_PATTERN = re.compile(r"(\d+)\s*(?:分钟|分|min\b)")
_HOURS_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:小时|hour|hr\b)")
_HALF_HOUR_PATTERN = re.compile(r"(?:半|半个)\s*(?:小时|hour|hr)")
_QUARTER_HOUR_PATTERN = re.compile(r"(?:一刻钟|15\s*分钟)")
_COUNT_PATTERN = re.compile(r"(?:推荐|最多|前|只要|要)\s*(\d+)\s*(?:家|个|条)")
_COORD_PATTERN = re.compile(r"(\d{2,3}\.\d{3,6})\s*[,，]\s*(\d{2,3}\.\d{3,6})")
_DISTANCE_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(公里|千米|km|米|m\b)")
_CITY_PATTERN = re.compile(r"(?:我在|位于|在)([\u4e00-\u9fa5]{2,8}?)(?:市|省)?")

#: 验证型意图：「附近有 X 吗」「X 在附近吗」「附近有没有 X」
#: 注意 alternation 顺序：长的模式必须在前，否则「附近」会先匹配、
#: 把「有星巴克」整体当成目标词。
_VERIFY_PATTERN = re.compile(
    r"(?:附近有没有|附近有没|附近有|有没有|有木有|这附近|附近|周边)\s*"
    r"(.{1,20}?)\s*(?:吗|么|吗呢|有吗|吗。|吗？)"
)
#: 「X 在附近吗」句式：品牌名在句首
_VERIFY_PREFIX_PATTERN = re.compile(r"^\s*(.{2,20}?)\s*(?:在附近|在周边|附近有|附近有没|就在附近)")
#: 明确指出是「某一家店」而非「某类店」的标志词
_SINGLE_STORE_MARKERS = ("店", "餐厅", "超市", "药房", "书店", "医院", "银行", "咖啡", "馆", "场")


@dataclass
class ParsedRequest:
    """从自然语言需求中解析出的结构化约束。"""

    raw: str
    category: str = ""
    typecode_prefix: str = ""
    origin: str = ""
    city: str = ""
    mode: TravelMode = TravelMode.WALKING
    mode_explicit: bool = False
    max_minutes: int = 15
    max_count: int = 3
    prefer_nearest: bool = True
    address_hint: str = ""
    #: 验证型意图：用户问的是"某一家店在不在"，而非"找某类店"。
    #: 为空表示探索型意图（找同类里的若干个）。
    verify_target: str = ""
    #: 验证型意图下用户问的类别（用于"附近没有这家店，但有这些同类"）
    verify_category: str = ""
    verify_typecode_prefix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "category": self.category,
            "typecode_prefix": self.typecode_prefix,
            "origin": self.origin,
            "city": self.city,
            "mode": self.mode.value,
            "mode_explicit": self.mode_explicit,
            "max_minutes": self.max_minutes,
            "max_count": self.max_count,
            "prefer_nearest": self.prefer_nearest,
            "verify_target": self.verify_target,
            "verify_category": self.verify_category,
            "verify_typecode_prefix": self.verify_typecode_prefix,
        }


#: 类别关键词 → 高德 typecode 前缀。顺序即优先级（先匹配到的胜出）。
CATEGORY_ALIASES: list[tuple[str, str]] = [
    ("咖啡", "0505"),
    ("咖啡馆", "0505"),
    ("奶茶", "0507"),
    ("茶馆", "0506"),
    ("茶艺", "0506"),
    ("甜品", "0509"),
    ("蛋糕", "0508"),
    ("火锅", "0501"),
    ("川菜", "0501"),
    ("中餐", "0501"),
    ("快餐", "0503"),
    ("简餐", "0503"),
    ("日料", "0501"),
    ("西餐", "0501"),
    ("餐厅", "0501"),
    ("饭店", "0501"),
    ("美食", "0501"),
    ("书店", "0612"),
    ("商场", "0601"),
    ("购物中心", "0601"),
    ("便利店", "0602"),
    ("超市", "0604"),
    ("药店", "0906"),
    ("药房", "0906"),
    ("医院", "0901"),
    ("健身房", "0801"),
    ("体育馆", "0801"),
    ("球场", "0801"),
    ("运动馆", "0801"),
    ("电影院", "0806"),
    ("酒吧", "0803"),
    ("公园", "1101"),
    ("美术馆", "1403"),
    ("艺术馆", "1403"),
    ("展览馆", "1403"),
    ("博物馆", "1402"),
    ("图书馆", "1405"),
    ("银行", "1601"),
    ("加油站", "0101"),
    ("停车场", "1509"),
]


#: 这些词出现在「地铁站」「公交站」等**地点名**里时，不代表用户要坐公共交通。
#: 例："我在武林广场地铁站，找咖啡馆" —— 起点是地铁站，不是出行方式。
_MODE_ALIAS_LOCATION_SUFFIXES = ("地铁站", "公交站", "地铁口", "公交站牌", "地铁出口", "地铁通道")


def _mode_alias_hit(text: str, alias: str) -> bool:
    """判断出行方式别名是否真的表达了出行方式。

    需要排除两种情况：

    1. **地点名**：``地铁站`` / ``公交站`` 里的「地铁」「公交」是地名的一部分，
       不是「我要坐地铁」的意思。这是实际踩到的坑——用户说
       「我在杭州武林广场地铁站」，若不排除就会被判成公共交通方式。
    2. **被更长词包含**：如「自行车」包含「骑」、「打车」包含「打」。
    """
    if alias not in text:
        return False

    if alias in ("地铁", "公交"):
        # 命中「地铁站」「公交站」这类地点名 → 不算出行方式声明
        for suffix in _MODE_ALIAS_LOCATION_SUFFIXES:
            if suffix in text and alias in suffix:
                # 该别名只出现在地点名里，没有独立的出行方式声明
                standalone = text.replace(suffix, "")
                if alias not in standalone:
                    return False

    # 「骑」必须是被当作独立词使用，否则「自行车」「骑车道」都会误判
    if alias == "骑":
        for other_alias, other_mode in MODE_ALIASES:
            if other_alias != "骑" and other_mode is TravelMode.BICYCLING:
                if other_alias in text:
                    return False
    return True


def parse_request(text: str) -> ParsedRequest:
    """把自然语言需求解析为结构化约束。

    出行方式：用户显式说明时按其表述（步行/骑车/开车/公交）；
    未说明时默认步行——周边探索场景下步行是最常见的默认假设，
    但 ``mode_explicit`` 会记录是否为用户显式指定，便于对外说明。
    """
    request = ParsedRequest(raw=text)

    coord = _COORD_PATTERN.search(text)
    if coord:
        request.origin = f"{coord.group(1)},{coord.group(2)}"

    minutes = _MINUTES_PATTERN.search(text)
    hours = _HOURS_PATTERN.search(text)
    half = _HALF_HOUR_PATTERN.search(text)
    quarter = _QUARTER_HOUR_PATTERN.search(text)
    if minutes:
        request.max_minutes = int(minutes.group(1))
    elif half:
        request.max_minutes = 30
    elif quarter:
        request.max_minutes = 15
    elif hours:
        request.max_minutes = int(float(hours.group(1)) * 60)
    else:
        request.max_minutes = 15

    count = _COUNT_PATTERN.search(text)
    if count:
        request.max_count = min(int(count.group(1)), 10)

    request.prefer_nearest = not any(
        token in text for token in ("优先评分", "优先好评", "优先热门", "优先便宜")
    )

    # 出行方式：先匹配更具体的方式（骑行/驾车/公交），最后才是步行
    for alias, mode in MODE_ALIASES:
        if _mode_alias_hit(text, alias):
            request.mode = mode
            request.mode_explicit = True
            break

    for alias, typecode in CATEGORY_ALIASES:
        if alias in text:
            request.category = alias
            request.typecode_prefix = typecode
            break

    # 验证型意图：「附近有星巴克吗」问的是"这一家"，不是"这一类"。
    # 必须在类别解析之后做——品牌名常含品类词（"星巴克"含"咖啡"），
    # 但不能因为含了品类词就把它当探索型处理。
    _detect_verify_intent(request, text)

    if not request.origin:
        city = _CITY_PATTERN.search(text)
        if city:
            request.city = city.group(1)
            request.address_hint = city.group(1)

    return request


def _detect_verify_intent(request: ParsedRequest, text: str) -> None:
    """识别"用户断言某家店存在"的验证型意图。

    用户说的词分三类，处理方式完全不同：

    ① **品类词**（"咖啡馆"）→ 探索型：找同类里可推荐的几家。
    ② **品牌名**（"星巴克"）→ 验证型：问的是这一家在不在。
    ③ **专有名词**（"星巴克西湖店"）→ 验证型：要精确到这一家。

    ②③ 若被当成 ① 处理，会产生**静默失败**：
    用户问星巴克，系统搜到瑞幸就回答"有，620 米"——
    地点真实、数据一致，评测完全抓不到，只有用户会发现答非所问。

    这里不做品牌→品类的枚举映射（那永远追不上高德的类目），
    而是把原词留给检索阶段，用返回结果里的 ``type`` 小类层级与
    POI 名称共同判定是否命中。
    """
    # 探索型的否定式：问的是"有什么""有哪些"，不是"有没有这家"
    if re.search(r"(?:有什么|有哪些|哪几家|几家|推荐)", text):
        return

    target = ""
    for pattern in (_VERIFY_PATTERN, _VERIFY_PREFIX_PATTERN):
        match = pattern.search(text)
        if not match:
            continue
        candidate = match.group(1).strip()
        # 去掉修饰词与地点前缀
        candidate = re.sub(
            r"^(?:有没有|有木有|一个|一家|个|家|的)+", "", candidate
        ).strip()
        candidate = re.sub(r"(?:的)?$", "", candidate).strip()
        if 1 < len(candidate) <= 20:
            target = candidate
            break

    if not target:
        return

    # 品类词本身就是可检索的类别，不构成验证型意图
    # （"附近有咖啡馆吗"→ 找咖啡馆，属于探索型）
    if target in {alias for alias, _ in CATEGORY_ALIASES}:
        return

    # 以品类词结尾但前面还有限定（如"星巴克咖啡专门店"）→ 仍是验证型，
    # 因为用户问的是这一家店而不是咖啡馆这个类别。
    # 但纯品类词（"咖啡馆"）已被上面排除。

    request.verify_target = target
    # 同时记录它所属的类别，便于"附近没有这家店，但有这些同类"作为退路
    for alias, typecode in CATEGORY_ALIASES:
        if alias in target:
            request.verify_category = alias
            request.verify_typecode_prefix = typecode
            break


#: 周边搜索半径的实际上限（米）。高德接口本身允许到 50000。
MAX_SEARCH_RADIUS = 8000


def radius_for(minutes: int, mode: TravelMode = TravelMode.WALKING) -> int:
    """按时间上限与出行方式推算周边搜索半径（米）。

    公式：``上限分钟 × 速度(米/分钟) × 绕路系数``，钳制在 200–8000 米。

    高德 ``radius`` 参数上限为 50000 米。取 8000 作为实际上限：既能容纳
    驾车 30 分钟左右的范围，又不会因为半径过大而召回大量无关 POI。

    注意上限必须高于各方式的自然半径，否则不同出行方式会被压成同一个
    半径、失去区分度（步行 15 分钟约 1.7km，驾车 15 分钟约 9km）。
    """
    computed = minutes * mode.speed_meters_per_minute * mode.detour_factor
    return max(200, min(MAX_SEARCH_RADIUS, int(round(computed))))


# ----------------------------------------------------------------------
# 确定性执行器
# ----------------------------------------------------------------------
@dataclass
class Candidate:
    """一个已通过类型校验、已获坐标、已算路径的候选地点。"""

    poi_id: str
    name: str
    address: str
    typecode: str
    location: str
    business_area: str = ""
    opening_hours: str = ""
    route_distance: int = 0
    route_duration: int = 0
    route_mode: str = TravelMode.WALKING.value
    step_summary: str = ""

    @property
    def travel_minutes(self) -> float:
        return self.route_duration / 60.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "poi_id": self.poi_id,
            "name": self.name,
            "address": self.address,
            "typecode": self.typecode,
            "location": self.location,
            "business_area": self.business_area,
            "opening_hours": self.opening_hours,
            "route_mode": self.route_mode,
            "route_distance": self.route_distance,
            "route_duration": self.route_duration,
            "travel_minutes": round(self.travel_minutes, 1),
            # 向后兼容别名：出行时间字段原本命名为 walk_duration
            "walk_duration": self.route_duration,
        }


@dataclass
class ExecutionResult:
    """一次执行的产出。"""

    answer: str
    parsed: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "parsed": self.parsed,
            "candidates": self.candidates,
            "trace": self.trace,
            "notes": self.notes,
            "status": self.status,
        }


class ReferenceExecutor:
    """确定性的 SKILL.md 流程实现。

    与 :class:`SkillAgent` 共用同一工具层，因此两者的工具调用轨迹
    可直接对照，用于定位"模型跑偏"还是"流程本身有缺陷"。
    """

    def __init__(self, client: AmapClient, *, max_candidates: int = 10) -> None:
        self.client = client
        self.dispatcher = ToolDispatcher(client)
        self.max_candidates = max_candidates

    def _plan_route(self, mode: TravelMode, origin: str, destination: str, city: str) -> RouteResult:
        """按出行方式调用对应的路径规划接口。"""
        if mode is TravelMode.BICYCLING:
            return self.client.direction_bicycling(origin, destination)
        if mode is TravelMode.DRIVING:
            return self.client.direction_driving(origin, destination)
        if mode is TravelMode.TRANSIT:
            return self.client.direction_transit(origin, destination, city=city, cityd=city)
        return self.client.direction_walking(origin, destination)

    def run(self, user_request: str) -> ExecutionResult:
        parsed = parse_request(user_request)
        notes: list[str] = []

        if not parsed.origin:
            notes.append("未解析到起点坐标，需要用户提供所在位置。")
            return ExecutionResult(
                answer="请提供你当前所在的经纬度，或告诉我附近的地标名称（如「武林广场地铁站」），我再为你查询周边推荐。",
                parsed=parsed.to_dict(),
                trace=self.client.trace(),
                notes=notes,
                status="needs_clarification",
            )

        if not parsed.typecode_prefix and not parsed.verify_target:
            notes.append("未解析到地点类别，需要澄清。")
            return ExecutionResult(
                answer="想找哪一类地方？（例如：咖啡馆、餐厅、公园、药店、书店）",
                parsed=parsed.to_dict(),
                trace=self.client.trace(),
                notes=notes,
                status="needs_clarification",
            )

        radius = radius_for(parsed.max_minutes, parsed.mode)

        # 步骤 1：周边搜索
        # 验证型意图用**原词**检索（品牌名/专名），探索型用类别词检索。
        search_keyword = parsed.verify_target or parsed.category
        pois = self.client.around_search(
            location=parsed.origin,
            radius=str(radius),
            keywords=search_keyword,
        )
        if len(pois) < 4:
            notes.append(f"周边搜索仅返回 {len(pois)} 个候选，补充关键词搜索。")
            pois = pois + self.client.text_search(
                keywords=search_keyword,
                city=parsed.city,
            )

        # 步骤 2：类型校验（同名去重，避免 text_search 补充结果与周边搜索重复）
        seen: set[str] = set()
        deduped = []
        for poi in pois:
            if poi.id in seen:
                continue
            seen.add(poi.id)
            deduped.append(poi)
        pois = deduped

        if parsed.verify_target:
            # 验证型：只认用户问的那一家。
            # 用两处证据判定——type 小类层级（"星巴克咖啡"）与 POI 名称。
            # 同类但不同品牌（瑞幸）不算命中。
            matched = [p for p in pois if p.matches_brand(parsed.verify_target)]
            if not matched:
                notes.append(f"未找到「{parsed.verify_target}」。")
            matched = matched[: self.max_candidates]
        else:
            matched = [p for p in pois if p.matches(parsed.typecode_prefix)]
            if not matched:
                notes.append("无类型匹配的候选。")
            matched = matched[: self.max_candidates]

        # 步骤 3：补齐坐标（并发）
        # 每个候选的详情查询彼此独立，可并发。
        details = self.client.map_concurrent(
            lambda poi: self.client.search_detail(poi.id),
            matched,
        )
        detail_pairs = [
            (poi, detail)
            for poi, detail in zip(matched, details)
            if detail is not None and getattr(detail, "location", "")
        ]

        # 步骤 4：路径规划（并发）
        # 路径规划只依赖起点坐标与目标坐标，互不影响，可并发。
        def _route_for(item):
            poi, detail = item
            try:
                return self._plan_route(parsed.mode, parsed.origin, detail.location, parsed.city)
            except AmapError:
                return None

        routes = self.client.map_concurrent(_route_for, detail_pairs)

        candidates: list[Candidate] = []
        limit_seconds = parsed.max_minutes * 60
        for (poi, detail), route in zip(detail_pairs, routes):
            if route is None:
                notes.append(f"{poi.name} 路线查询失败，未纳入推荐。")
                continue

            candidate = Candidate(
                poi_id=poi.id,
                name=poi.name,
                address=poi.address or detail.address,
                typecode=poi.typecode,
                location=detail.location,
                business_area=detail.business_area,
                opening_hours=detail.opening_hours,
                route_mode=parsed.mode.value,
                route_distance=route.distance,
                route_duration=route.duration,
                step_summary=_summarize_segments(route),
            )
            # 硬性条件：出行时间必须来自路径规划结果
            if candidate.route_duration <= limit_seconds:
                candidates.append(candidate)

        # 步骤 5：排序（默认按出行耗时升序）
        candidates.sort(key=lambda c: (c.route_duration, c.route_distance))
        selected = candidates[: parsed.max_count]

        if len(selected) < parsed.max_count:
            notes.append(
                f"满足 {parsed.max_minutes} 分钟{parsed.mode.label}限制的候选仅 {len(selected)} 个，"
                f"少于期望的 {parsed.max_count} 个。"
            )

        answer = render_answer(parsed, selected, notes)
        return ExecutionResult(
            answer=answer,
            parsed=parsed.to_dict(),
            candidates=[c.to_dict() for c in selected],
            trace=self.client.trace(),
            notes=notes,
            status="ok" if selected else "no_result",
        )


def _summarize_segments(route: RouteResult) -> str:
    """从路径分段中提取一句简短的出行指引。"""
    if not route.segments:
        return ""
    parts: list[str] = []
    for segment in route.segments[:3]:
        if isinstance(segment, dict):
            instruction = str(segment.get("instruction", "")).strip()
            kind = str(segment.get("kind", "")).strip()
            if kind and kind != "walking":
                parts.append(f"{kind}")
            if instruction:
                parts.append(instruction)
    return "；".join(parts[:2])


def _format_distance(meters: int) -> str:
    if meters < 1000:
        return f"{meters} 米"
    return f"{meters / 1000:.1f} 公里"


def _reason(candidate: Candidate, limit_minutes: int, mode: TravelMode) -> str:
    """生成只基于已有数据的推荐理由。"""
    slack = limit_minutes - candidate.travel_minutes
    reasons: list[str] = []
    if slack >= 3:
        reasons.append(f"{mode.label} {candidate.travel_minutes:.0f} 分钟，在 {limit_minutes} 分钟上限内余量较充足")
    else:
        reasons.append(f"{mode.label} {candidate.travel_minutes:.0f} 分钟，符合 {limit_minutes} 分钟以内的要求")
    if candidate.business_area:
        reasons.append(f"位于{candidate.business_area}")
    if candidate.opening_hours:
        reasons.append(f"营业时间 {candidate.opening_hours}")
    if candidate.step_summary:
        reasons.append(candidate.step_summary)
    return "；".join(reasons) if reasons else f"{mode.label}时间符合要求"


def render_answer(
    parsed: ParsedRequest,
    selected: list[Candidate],
    notes: list[str],
) -> str:
    """按 SKILL.md 规定的格式渲染回答。"""
    mode = parsed.mode

    # ---- 验证型意图：用户问的是"这一家在不在" ----
    if parsed.verify_target:
        if not selected:
            lines = [
                f"以起点 {parsed.origin} 为中心，在 {parsed.max_minutes} 分钟{mode.label}范围内"
                f"**没有找到「{parsed.verify_target}」**。",
                "",
                "建议：可以换个更准确的名字或地标名再试一次；"
                "也可以扩大时间上限或换个出发点再查。",
            ]
            if notes:
                lines.append("")
                lines.append("**说明**：" + "；".join(notes))
            return "\n".join(lines)

        mode_clause = f"{mode.label} {parsed.max_minutes} 分钟"
        lines = [
            f"根据你提供的起点（{parsed.origin}），"
            f"以{mode_clause}为限，**「{parsed.verify_target}」** 存在：",
            "",
            f"| # | 名称 | 地址 | {mode.distance_label} | {mode.time_label} | 推荐理由 |",
            "|---|------|------|---------|---------|---------|",
        ]
        for index, candidate in enumerate(selected, start=1):
            lines.append(
                f"| {index} | {candidate.name} | {candidate.address or '（地址未返回）'} "
                f"| {_format_distance(candidate.route_distance)} "
                f"| 约 {candidate.travel_minutes:.0f} 分钟 "
                f"| {_reason(candidate, parsed.max_minutes, mode)} |"
            )
        lines.append("")
        lines.append(f"**说明**：距离与时间取自高德{mode.label}路径规划结果。")
        if notes:
            lines.append("；".join(notes) + "。")
        return "\n".join(lines)

    if not selected:
        lines = [
            f"以起点 {parsed.origin} 为中心，在 {parsed.max_minutes} 分钟{mode.label}范围内"
            f"未找到符合条件的「{parsed.category}」。",
            "",
            "建议：可以适当放宽时间上限，或换一个更宽泛的关键词再试一次。",
        ]
        if notes:
            lines.append("")
            lines.append("**说明**：" + "；".join(notes))
        return "\n".join(lines)

    mode_clause = f"{mode.label} {parsed.max_minutes} 分钟"
    lines = [
        f"根据你提供的起点（{parsed.origin}），以{mode_clause}为限，"
        f"筛选出以下 {len(selected)} 家{parsed.category}：",
        "",
        f"| # | 名称 | 地址 | {mode.distance_label} | {mode.time_label} | 推荐理由 |",
        "|---|------|------|---------|---------|---------|",
    ]
    for index, candidate in enumerate(selected, start=1):
        lines.append(
            f"| {index} | {candidate.name} | {candidate.address or '（地址未返回）'} "
            f"| {_format_distance(candidate.route_distance)} "
            f"| 约 {candidate.travel_minutes:.0f} 分钟 "
            f"| {_reason(candidate, parsed.max_minutes, mode)} |"
        )

    lines.append("")
    lines.append(f"**说明**：距离与时间取自高德{mode.label}路径规划结果。")
    if notes:
        lines.append("；".join(notes) + "。")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# LLM 驱动的 Skill Agent
# ----------------------------------------------------------------------
SYSTEM_PROMPT = """你是一个周边地点推荐助手。你必须严格按照 SKILL.md 中描述的流程完成任务。

关键规则（不可违背）：
1. 只使用高德工具返回的数据，不得使用记忆中的信息。
2. 距离与时间必须来自路径规划接口（maps_direction_walking / maps_bicycling /
   maps_direction_driving / maps_direction_transit_integrated），
   禁止用直线距离估算。
3. 出行方式按用户需求选择；用户未说明时默认步行，并在回答中体现所采用的出行方式。
4. maps_around_search / maps_text_search 返回的 POI 不含坐标，必须先调
   maps_search_detail 获取 location，才能调路径规划接口。
5. 超过用户时间上限的地点，不得列入符合条件的结果。
6. 安静程度、人均消费、排队情况、评分等信息若无数据支撑，不得编造，需标注「未核实」。
7. 推荐最多 3 个，数量不足时如实说明原因。
8. 工具调用失败时如实说明失败，不要重试超过 2 次。

最终以 Markdown 表格输出：名称、地址、距离、时间、推荐理由。
表头需体现实际采用的出行方式（如「步行距离 / 步行时间」）。
"""


class SkillAgent:
    """由 LLM 读取 SKILL.md 指令后自主执行工具调用的 Agent。

    与评测平台行为对齐：平台加载提交的 Skill，提供统一的模型与高德工具配置，
    由模型按 Skill 指令完成单轮任务。
    """

    def __init__(
        self,
        llm: ChatLLM,
        client: AmapClient,
        skill_instructions: str,
        *,
        max_tool_rounds: int = 16,
    ) -> None:
        self.llm = llm
        self.dispatcher = ToolDispatcher(client)
        self.skill_instructions = skill_instructions
        self.max_tool_rounds = max_tool_rounds

    def run(self, user_request: str) -> ExecutionResult:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT + "\n\n<SKILL>\n" + self.skill_instructions + "\n</SKILL>"},
            {"role": "user", "content": user_request},
        ]

        for _ in range(self.max_tool_rounds):
            message = self.llm.chat(messages, tools=TOOL_SPECS)
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                content = (message.get("content") or "").strip()
                return ExecutionResult(
                    answer=content,
                    trace=self.dispatcher.client.trace(),
                    status="ok" if content else "empty_answer",
                )

            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                function = call.get("function", {})
                name = function.get("name", "")
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                output = self.dispatcher.dispatch(name, arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "name": name,
                        "content": output,
                    }
                )

        return ExecutionResult(
            answer="抱歉，处理请求的工具调用轮次已达上限，未能完成推荐。",
            trace=self.dispatcher.client.trace(),
            status="max_rounds_exceeded",
        )
