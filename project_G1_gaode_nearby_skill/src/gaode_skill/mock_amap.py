"""Mock 高德后端：无需 API Key 即可端到端跑通评测流水线。

用途：
* CI / 回归测试：验证 Skill 流程、轨迹复算、规则校验、AI 评审的链路正确
* 无 Key 环境下的流程演示
* 构造边界场景（无结果、路线失败、类型不符）以验证异常处理分支

Mock 数据基于真实高德 POI 结构（``id``/``name``/``address``/``typecode``/
``location``/``biz_ext``）与步行路径结构（``distance`` 米 / ``duration`` 秒）。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from .amap_client import AmapError

#: 城市中心点（经度,纬度），用于生成 mock POI 的坐标。
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "杭州": (120.1618, 30.2745),
    "上海": (121.4737, 31.2304),
    "北京": (116.3975, 39.9010),
    "深圳": (114.0570, 22.5420),
    "广州": (113.3240, 23.1380),
    "成都": (104.0810, 30.6570),
}

#: 类别 → (typecode, 名称模板)
CATEGORY_FIXTURES: dict[str, tuple[str, list[str]]] = {
    "咖啡": (
        "050500",
        ["星巴克（{s}店）", "瑞幸咖啡（{s}店）", "漫咖啡（{s}店）", "Manner Coffee（{s}店）", "Seesaw Coffee"],
    ),
    "便利店": ("060200", ["全家便利店（{s}店）", "罗森便利店（{s}店）", "7-ELEVEn（{s}店）"]),
    "公园": ("110100", ["{s}公园", "{s}滨江公园", "{s}中心公园", "人民公园（{s}）"]),
    "书店": ("061205", ["新华书店（{s}店）", "言几又（{s}店）", "钟书阁（{s}店）"]),
    "药店": ("090601", ["国大药房（{s}店）", "老百姓大药房（{s}店）", "益丰大药房（{s}店）"]),
    "餐厅": ("050100", ["外婆家（{s}店）", "海底捞（{s}店）", "西贝莜面村（{s}店）", "绿茶餐厅（{s}店）"]),
    "美术馆": ("140300", ["{s}美术馆", "{s}艺术馆"]),
    "购物中心": ("060101", ["{s}购物中心", "{s}万达广场", "{s}印象城"]),
}


@dataclass
class MockAmapConfig:
    """Mock 行为配置。"""

    #: 返回空结果（用于验证"无结果"分支）
    empty: bool = False
    #: 让路线规划失败（用于验证"查询失败"分支）
    fail_routes: bool = False
    #: 让搜索返回类型不符的 POI（用于验证类型筛选分支）
    wrong_type: bool = False
    #: 步行时长放大系数（用于构造超出时间上限的候选）
    duration_scale: float = 1.0


class MockAmapClient:
    """与 :class:`gaode_skill.amap_client.AmapClient` 接口一致的 Mock 实现。

    仅实现评测所需的 5 个方法：``around_search`` / ``text_search`` /
    ``search_detail`` / ``direction_walking`` / ``geo``。
    """

    def __init__(self, config: MockAmapConfig | None = None) -> None:
        self.config = config or MockAmapConfig()
        self.calls: list[Any] = []
        self._pois: dict[str, dict[str, Any]] = {}

    # -- 内部 ---------------------------------------------------------
    def _record(self, tool: str, params: dict[str, Any], ok: bool, result: Any = None, error: str = "") -> None:
        self.calls.append(
            type(
                "Call",
                (),
                {
                    "tool": tool,
                    "params": params,
                    "ok": ok,
                    "result": result,
                    "error": error,
                    "elapsed_ms": 1,
                },
            )()
        )

    def _city_of(self, location: str) -> tuple[str, tuple[float, float]]:
        lng, lat = (float(x) for x in location.split(","))
        best_city = "杭州"
        best_dist = float("inf")
        for city, (clng, clat) in CITY_CENTERS.items():
            dist = math.hypot((lng - clng) * math.cos(math.radians(lat)), lat - clat)
            if dist < best_dist:
                best_dist = dist
                best_city = city
        return best_city, (lng, lat)

    def _make_pois(self, keywords: str, location: str) -> list[dict[str, Any]]:
        if self.config.empty:
            return []

        city, (lng, lat) = self._city_of(location)
        typecode, names = CATEGORY_FIXTURES.get(
            keywords,
            ("050000", [f"{keywords}示例店{i + 1}" for i in range(4)]),
        )
        if self.config.wrong_type:
            typecode = "050300"  # 快餐，与咖啡/餐厅等需求不匹配

        pois = []
        for index, template in enumerate(names):
            # 距离按 200m 递增，制造可预期的升序排序
            distance_m = 200 + index * 260
            delta_lng = distance_m / (111_320 * math.cos(math.radians(lat)))
            poi_lng = round(lng + delta_lng, 6)
            poi_lat = round(lat + (index * 0.0004), 6)
            poi_id = f"MOCK{city}{typecode}{index:02d}"
            poi = {
                "id": poi_id,
                "name": template.format(s=city),
                "address": f"{city}市示例路 {index + 1} 号",
                "typecode": typecode,
                "location": f"{poi_lng},{poi_lat}",
                "distance": distance_m,
                "business_area": f"{city}市中心",
                "biz_ext": {"opentime": "07:30-22:00"},
            }
            self._pois[poi_id] = poi
            pois.append(poi)
        return pois

    # -- 接口 ---------------------------------------------------------
    def around_search(self, location: str, radius: str = "1000", keywords: str = "", **_: Any) -> list[Any]:
        pois = self._make_pois(keywords, location)
        self._record(
            "maps_around_search",
            {"location": location, "radius": radius, "keywords": keywords},
            True,
            {"pois": [{k: v for k, v in p.items() if k in ("id", "name", "address", "typecode")} for p in pois]},
        )
        return [_PoiView(p) for p in pois]

    def text_search(self, keywords: str, city: str = "", **_: Any) -> list[Any]:
        center = CITY_CENTERS.get(city, (120.16, 30.27))
        pois = self._make_pois(keywords, f"{center[0]},{center[1]}")
        self._record(
            "maps_text_search",
            {"keywords": keywords, "city": city},
            True,
            {"pois": [{k: v for k, v in p.items() if k in ("id", "name", "address", "typecode")} for p in pois]},
        )
        return [_PoiView(p) for p in pois]

    def search_detail(self, poi_id: str) -> Any:
        poi = self._pois.get(poi_id)
        if poi is None:
            self._record("maps_search_detail", {"id": poi_id}, False, None, "poi not found")
            raise MockAmapError("poi detail empty")
        detail = {
            "id": poi["id"],
            "name": poi["name"],
            "location": poi["location"],
            "address": poi["address"],
            "business_area": poi["business_area"],
            "city": poi["city"] if "city" in poi else "",
            "type": poi["typecode"],
            "alias": "",
            "biz_ext": poi["biz_ext"],
        }
        self._record("maps_search_detail", {"id": poi_id}, True, detail)
        return _DetailView(detail)

    def direction_walking(self, origin: str, destination: str) -> Any:
        if self.config.fail_routes:
            self._record(
                "maps_direction_walking",
                {"origin": origin, "destination": destination},
                False,
                None,
                "Direction Walking failed: service unavailable",
            )
            raise MockAmapError("Direction Walking failed: service unavailable")

        olng, olat = (float(x) for x in origin.split(","))
        dlng, dlat = (float(x) for x in destination.split(","))
        straight = math.hypot((dlng - olng) * math.cos(math.radians(olat)), dlat - olat) * 111_320
        # 步行路线通常比直线长 1.3–1.5 倍
        distance = int(straight * 1.4)
        # 80 米/分钟
        duration = int(distance / 80 * 60 * self.config.duration_scale)
        result = {
            "route": {
                "origin": origin,
                "destination": destination,
                "paths": [
                    {
                        "distance": distance,
                        "duration": duration,
                        "steps": [{"instruction": "向东步行", "road": "示例路", "distance": distance, "duration": duration}],
                    }
                ],
            }
        }
        self._record("maps_direction_walking", {"origin": origin, "destination": destination}, True, result)
        return _WalkView(distance, duration)

    def geo(self, address: str, city: str = "") -> str:
        center = CITY_CENTERS.get(city, (120.16, 30.27))
        self._record("maps_geo", {"address": address, "city": city}, True, {"location": f"{center[0]},{center[1]}"})
        return f"{center[0]},{center[1]}"

    def trace(self) -> list[dict[str, Any]]:
        return [
            {
                "tool": c.tool,
                "params": c.params,
                "ok": c.ok,
                "result": c.result,
                "error": c.error,
                "elapsed_ms": c.elapsed_ms,
            }
            for c in self.calls
        ]


class MockAmapError(AmapError):
    """Mock 模式下模拟的高德接口错误。"""

    def __init__(self, message: str, infocode: str = "MOCK") -> None:
        super().__init__(message, infocode=infocode)


class _PoiView:
    """与 Poi 接口一致的只读视图。"""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.id = raw["id"]
        self.name = raw["name"]
        self.address = raw["address"]
        self.typecode = raw["typecode"]

    def matches(self, prefix: str) -> bool:
        return self.typecode.startswith(prefix)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "address": self.address, "typecode": self.typecode}


class _DetailView:
    """与 PoiDetail 接口一致的只读视图。"""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.id = raw["id"]
        self.name = raw["name"]
        self.location = raw["location"]
        self.address = raw["address"]
        self.business_area = raw["business_area"]
        self.city = raw["city"]
        self.type = raw["type"]
        self.alias = raw["alias"]
        self.biz_ext = raw["biz_ext"]

    @property
    def opening_hours(self) -> str:
        return str(self.biz_ext.get("opentime", ""))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "location": self.location,
            "address": self.address,
            "business_area": self.business_area,
            "city": self.city,
            "type": self.type,
            "alias": self.alias,
            "biz_ext": self.biz_ext,
        }


class _WalkView:
    """与 WalkPath 接口一致的只读视图。"""

    def __init__(self, distance: int, duration: int) -> None:
        self.distance = distance
        self.duration = duration
        self.steps = []

    @property
    def minutes(self) -> float:
        return self.duration / 60.0

    def to_dict(self) -> dict[str, Any]:
        return {"distance": self.distance, "duration": self.duration, "minutes": round(self.minutes, 1), "steps": self.steps}
