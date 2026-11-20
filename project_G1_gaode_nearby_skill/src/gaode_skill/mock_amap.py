"""Mock 高德后端：无需 API Key 即可端到端跑通评测流水线。

用途：
* CI / 回归测试：验证 Skill 流程、轨迹复算、规则校验、AI 评审的链路正确
* 无 Key 环境下的流程演示
* 构造边界场景（无结果、路线失败、类型不符）以验证异常处理分支

Mock 数据基于真实高德 POI 结构（``id``/``name``/``address``/``typecode``/
``location``/``biz_ext``）与四种路径规划接口的**异构**返回结构：

* 步行/驾车：``route.paths[]``
* 骑行(v4)：``data.paths[]``
* 公交：``route.distance`` + ``route.transits[]``
"""

from __future__ import annotations

import math
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")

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

#: 类别 → 中文类别路径前缀（大类;中类），与真实高德 type 字段格式一致。
#: 真实 API 还会带第三段小类（常常是品牌名），这里用 CATEGORY_FIXTURES 的
#: 名称模板推导，让 Mock 的行为与真实 API 保持一致。
CATEGORY_TYPE_PATHS: dict[str, str] = {
    "050500": "餐饮服务;咖啡厅",
    "060200": "购物服务;便利店",
    "110100": "风景名胜;公园",
    "061205": "购物服务;书店",
    "090601": "医疗保健服务;药店",
    "050100": "餐饮服务;中餐厅",
    "140300": "科教文化服务;美术馆",
    "060101": "购物服务;购物中心",
    "050300": "餐饮服务;快餐",
}

#: 各出行方式的 (直线→实际 距离系数, 米/分钟 速度)。
MODE_PROFILES: dict[str, tuple[float, float]] = {
    "walking": (1.4, 80.0),
    "bicycling": (1.25, 250.0),
    "driving": (1.5, 400.0),
    "transit": (1.6, 250.0),
}


@dataclass
class MockAmapConfig:
    """Mock 行为配置。"""

    #: 返回空结果（用于验证"无结果"分支）
    empty: bool = False
    #: 让路径规划失败（用于验证"查询失败"分支）
    fail_routes: bool = False
    #: 让搜索返回类型不符的 POI（用于验证类型筛选分支）
    wrong_type: bool = False
    #: 出行时长放大系数（用于构造超出时间上限的候选）
    duration_scale: float = 1.0


class MockAmapClient:
    """与 :class:`gaode_skill.amap_client.AmapClient` 接口一致的 Mock 实现。"""

    def __init__(self, config: MockAmapConfig | None = None) -> None:
        self.config = config or MockAmapConfig()
        self.calls: list[Any] = []
        self._pois: dict[str, dict[str, Any]] = {}
        #: 与 AmapClient 保持一致的并发上限
        self.max_concurrency = 6
        self._lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(self.max_concurrency)

    # -- 内部 ---------------------------------------------------------
    def _record(self, tool: str, params: dict[str, Any], ok: bool, result: Any = None, error: str = "") -> None:
        call = type(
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
        with self._lock:
            self.calls.append(call)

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

        # 品牌检索：keywords 不是已知类别时，视为品牌名，
        # 只返回名称里含该品牌词的 POI（与真实高德行为一致）。
        if keywords not in CATEGORY_FIXTURES:
            matched = [
                (tc, n)
                for tc, group in CATEGORY_FIXTURES.values()
                for n in group
                if keywords in n
            ]
            if matched:
                typecode = matched[0][0]
                names = [n for _, n in matched]
            else:
                # 真实 API 对不存在的品牌返回 count=0
                typecode = "050000"
                names = []

        pois = []
        type_prefix = CATEGORY_TYPE_PATHS.get(typecode, "")
        for index, template in enumerate(names):
            distance_m = 200 + index * 260
            delta_lng = distance_m / (111_320 * math.cos(math.radians(lat)))
            poi_lng = round(lng + delta_lng, 6)
            poi_lat = round(lat + (index * 0.0004), 6)
            poi_id = f"MOCK{city}{typecode}{index:02d}"
            name = template.format(s=city)
            # 真实高德的 type 第三段（小类）常常就是品牌名，
            # 这里取名称里第一个「（」之前的部分作为小类，与真实行为对齐。
            brand = name.split("（")[0].split("(")[0].strip()
            type_path = f"{type_prefix};{brand}" if type_prefix else ""
            poi = {
                "id": poi_id,
                "name": name,
                "address": f"{city}市示例路 {index + 1} 号",
                "typecode": typecode,
                "type": type_path,
                "location": f"{poi_lng},{poi_lat}",
                "distance": distance_m,
                "business_area": f"{city}市中心",
                "city": city,
                "biz_ext": {"opentime": "07:30-22:00"},
            }
            self._pois[poi_id] = poi
            pois.append(poi)
        return pois

    # -- 搜索 ---------------------------------------------------------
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
            "city": poi["city"],
            "type": poi["typecode"],
            "alias": "",
            "biz_ext": poi["biz_ext"],
        }
        self._record("maps_search_detail", {"id": poi_id}, True, detail)
        return _DetailView(detail)

    # -- 路径规划（四种方式，返回结构各不相同）------------------------
    def _plan(self, mode: str, origin: str, destination: str) -> tuple[int, int]:
        olng, olat = (float(x) for x in origin.split(","))
        dlng, dlat = (float(x) for x in destination.split(","))
        straight = math.hypot((dlng - olng) * math.cos(math.radians(olat)), dlat - olat) * 111_320
        factor, speed = MODE_PROFILES[mode]
        distance = int(straight * factor)
        duration = int(distance / speed * 60 * self.config.duration_scale)
        return distance, duration

    def _fail(self, tool: str, origin: str, destination: str, message: str) -> None:
        self._record(
            tool,
            {"origin": origin, "destination": destination},
            False,
            None,
            message,
        )
        raise MockAmapError(message)

    def direction_walking(self, origin: str, destination: str) -> Any:
        if self.config.fail_routes:
            self._fail("maps_direction_walking", origin, destination, "Direction Walking failed: service unavailable")
        distance, duration = self._plan("walking", origin, destination)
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

    def direction_bicycling(self, origin: str, destination: str) -> Any:
        if self.config.fail_routes:
            self._fail("maps_bicycling", origin, destination, "Direction bicycling failed: service unavailable")
        distance, duration = self._plan("bicycling", origin, destination)
        # v4 接口：数据挂在 data 下
        result = {
            "data": {
                "origin": origin,
                "destination": destination,
                "paths": [
                    {
                        "distance": distance,
                        "duration": duration,
                        "steps": [{"instruction": "沿示例路骑行", "road": "示例路", "distance": distance, "duration": duration}],
                    }
                ],
            }
        }
        self._record("maps_bicycling", {"origin": origin, "destination": destination}, True, result)
        return _WalkView(distance, duration)

    def direction_driving(self, origin: str, destination: str) -> Any:
        if self.config.fail_routes:
            self._fail("maps_direction_driving", origin, destination, "Direction Driving failed: service unavailable")
        distance, duration = self._plan("driving", origin, destination)
        result = {
            "route": {
                "origin": origin,
                "destination": destination,
                "paths": [
                    {
                        "distance": distance,
                        "duration": duration,
                        "steps": [{"instruction": "驾车沿示例路行驶", "road": "示例路", "distance": distance, "duration": duration}],
                    }
                ],
            }
        }
        self._record("maps_direction_driving", {"origin": origin, "destination": destination}, True, result)
        return _WalkView(distance, duration)

    def direction_transit(self, origin: str, destination: str, city: str = "", cityd: str = "") -> Any:
        if self.config.fail_routes:
            self._fail(
                "maps_direction_transit_integrated",
                origin,
                destination,
                "Direction Transit Integrated failed: service unavailable",
            )
        distance, duration = self._plan("transit", origin, destination)
        walk_distance = int(distance * 0.06)
        walk_duration = int(walk_distance / 80 * 60)
        result = {
            "route": {
                "origin": origin,
                "destination": destination,
                "distance": distance,
                "transits": [
                    {
                        "duration": duration,
                        "walking_distance": walk_distance,
                        "segments": [
                            {
                                "walking": {
                                    "origin": origin,
                                    "destination": "示例公交站",
                                    "distance": walk_distance,
                                    "duration": walk_duration,
                                    "steps": [{"instruction": "步行至公交站", "road": "示例路"}],
                                },
                                "bus": {
                                    "origin": "示例公交站",
                                    "destination": "目的地站",
                                    "distance": distance - walk_distance * 2,
                                    "duration": duration - walk_duration * 2,
                                    "instruction": "乘公交",
                                },
                            }
                        ],
                    }
                ],
            }
        }
        self._record(
            "maps_direction_transit_integrated",
            {"origin": origin, "destination": destination, "city": city, "cityd": cityd},
            True,
            result,
        )
        return _WalkView(distance, duration)

    # -- 地理编码 -----------------------------------------------------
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

    # ------------------------------------------------------------------
    # 并发（与 AmapClient 接口一致）
    # ------------------------------------------------------------------
    def map_concurrent(
        self,
        fn: Callable[[T], Any],
        items: Iterable[T],
        *,
        max_workers: int | None = None,
    ) -> list[Any]:
        """并发执行 ``fn``，返回与 ``items`` 顺序一致的结果。

        Mock 端也要真实走线程池，否则测试测不到并发路径的正确性
        （尤其是"结果顺序必须与输入一致"这一点）。
        """
        items = list(items)
        if not items:
            return []
        if len(items) == 1:
            return [self._safe_call(fn, items[0])]

        workers = max_workers or self.max_concurrency

        def _guarded(item: T) -> Any:
            with self._semaphore:
                return self._safe_call(fn, item)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_guarded, items))

    @staticmethod
    def _safe_call(fn: Callable[[T], Any], item: T) -> Any:
        try:
            return fn(item)
        except AmapError:
            return None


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
        #: 中文类别路径，如 ``餐饮服务;咖啡厅;星巴克咖啡``
        self.type = raw.get("type", "")

    @property
    def type_parts(self) -> list[str]:
        return [p for p in self.type.split(";") if p]

    @property
    def brand(self) -> str:
        parts = self.type_parts
        return parts[2] if len(parts) >= 3 else ""

    def matches(self, prefix: str) -> bool:
        return self.typecode.startswith(prefix)

    def matches_type_name(self, keyword: str) -> bool:
        return bool(keyword) and keyword in self.type

    def matches_brand(self, brand: str) -> bool:
        """判断 POI 是否就是用户问的那一家（type 小类层级 + 名称两处证据）。"""
        if not brand:
            return False
        return brand in self.type or brand in self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "address": self.address,
            "typecode": self.typecode,
            "type": self.type,
        }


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
    """与 RouteResult 接口一致的只读视图。"""

    def __init__(self, distance: int, duration: int) -> None:
        self.distance = distance
        self.duration = duration
        self.segments: list[Any] = []
        self.steps: list[Any] = []

    @property
    def minutes(self) -> float:
        return self.duration / 60.0

    @property
    def km(self) -> float:
        return self.distance / 1000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "distance": self.distance,
            "duration": self.duration,
            "minutes": round(self.minutes, 1),
            "km": round(self.km, 2),
            "segments": self.segments,
        }
