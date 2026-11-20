"""高德开放平台 Web Service API 客户端。

严格镜像官方 MCP Server (`@amap/amap-maps-mcp-server`) 的工具契约：

| MCP 工具 | 本模块方法 | 底层接口 |
|---|---|---|
| `maps_around_search` | `around_search` | `/v3/place/around` |
| `maps_text_search` | `text_search` | `/v3/place/text` |
| `maps_search_detail` | `search_detail` | `/v3/place/detail` |
| `maps_direction_walking` | `direction_walking` | `/v3/direction/walking` |
| `maps_bicycling` | `direction_bicycling` | `/v4/direction/bicycling` |
| `maps_direction_driving` | `direction_driving` | `/v3/direction/driving` |
| `maps_direction_transit_integrated` | `direction_transit` | `/v3/direction/transit/integrated` |
| `maps_geo` | `geo` | `/v3/geocode/geo` |
| `maps_regeocode` | `regeocode` | `/v3/geocode/regeo` |

## 三条关键契约

1. `around_search` / `text_search` 返回的 POI **不含坐标**，只有
   `id` / `name` / `address` / `typecode`。必须再调 `search_detail`
   才能拿到 `location`，否则无法发起路径规划。
2. **四种路径规划接口的返回结构互不相同**：

   | 工具 | 数据根 | 耗时/距离字段 |
   |---|---|---|
   | `maps_direction_walking` | `route.paths[]` | `distance`(米) / `duration`(秒) |
   | `maps_direction_driving` | `route.paths[]` | `distance`(米) / `duration`(秒) |
   | `maps_bicycling` | `data.paths[]` | `distance`(米) / `duration`(秒) |
   | `maps_direction_transit_integrated` | `route.transits[]` | `route.distance`(米) / `transit.duration`(秒) |

   骑行接口挂在 `data` 下（v4 接口），公交接口用的是 `transits` 而非 `paths`
   ——这是最容易写错的地方。:func:`_normalize_route` 把它们统一成
   :class:`RouteResult`，让上层只面对一种数据结构。
3. 坐标格式统一为 `经度,纬度`，且必须与高德 GCJ-02 坐标系一致。
   公交跨城场景必须同时传 `city` 与 `cityd`。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, TypeVar

AMAP_BASE = "https://restapi.amap.com"

#: 高德「QPS 超限」的 infocode。这类错误是瞬时的，必须重试。
#: 实测并发调用时最常见的失败原因就是它（CUQPS_HAS_EXCEEDED_THE_LIMIT）。
QPS_INFOCODES = {"10021", "10029"}

T = TypeVar("T")

#: 高德 POI 大类/中类编码表（节选，覆盖 Skill 中用到的类别）。
#: 完整表见 https://lbs.amap.com/api/webservice/guide/api/search/
POI_TYPECODES: dict[str, str] = {
    # 餐饮
    "咖啡厅": "0505",
    "中餐厅": "0501",
    "快餐": "0503",
    "休闲餐饮": "0504",
    "茶艺馆": "0506",
    "冷饮店": "0507",
    "糕饼店": "0508",
    "甜品店": "0509",
    # 购物
    "购物中心": "0601",
    "便利店": "0602",
    "超市": "0604",
    "书店": "0612",
    # 体育休闲
    "运动场馆": "0801",
    "电影院": "0806",
    "酒吧": "0803",
    # 医疗
    "医院": "0901",
    "药店": "0906",
    # 风景名胜
    "公园": "1101",
    # 科教文化
    "图书馆": "1405",
    # 金融
    "银行": "1601",
    # 汽车
    "加油站": "0101",
    # 交通
    "停车场": "1509",
}


class AmapError(RuntimeError):
    """高德接口返回非 1 状态时抛出，携带原始 infocode 便于归因。"""

    def __init__(self, message: str, infocode: str = "") -> None:
        super().__init__(message)
        self.infocode = infocode


@dataclass
class Poi:
    """周边/关键词搜索返回的 POI。

    注意：**MCP server 裁剪掉了 ``location``**，此结构不含坐标。
    但 ``type`` 字段（中文层级路径，如 ``餐饮服务;咖啡厅;星巴克咖啡``）是有的，
    且比 typecode 更适合做类别判断——它直接给出语义。
    """

    id: str
    name: str
    address: str
    typecode: str
    #: 中文层级路径：大类;中类;小类，如 ``餐饮服务;咖啡厅;星巴克咖啡``。
    #: 小类常常就是品牌名（"星巴克咖啡"），可直接用于验证型意图。
    type: str = ""

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Poi":
        return cls(
            id=str(raw.get("id", "")),
            name=str(raw.get("name", "")),
            address=str(raw.get("address", "")),
            typecode=str(raw.get("typecode", "")),
            type=str(raw.get("type", "") or ""),
        )

    @property
    def type_parts(self) -> list[str]:
        """``type`` 拆成层级列表，如 ``["餐饮服务", "咖啡厅", "星巴克咖啡"]``。"""
        return [p for p in self.type.split(";") if p]

    @property
    def brand(self) -> str:
        """小类层级通常就是品牌名（"星巴克咖啡"）；无小类时返回空。

        高德的 type 路径第三段是小类；餐饮类的小类常常是具体品牌，
        这让"用户问某品牌在不在"可以被直接判定，而不必依赖名称模糊匹配。
        """
        parts = self.type_parts
        return parts[2] if len(parts) >= 3 else ""

    def matches(self, typecode_prefix: str) -> bool:
        """判断 POI 是否属于给定 typecode 类别（前缀匹配，支持大类）。"""
        return bool(self.typecode) and self.typecode.startswith(typecode_prefix)

    def matches_type_name(self, keyword: str) -> bool:
        """判断 POI 的中文类别路径是否命中关键词。

        比 typecode 前缀更适合处理"表里没有收录的类别"：
        高德返回的 ``type`` 字段本身就是语义证据。
        """
        if not keyword:
            return False
        return keyword in self.type

    def matches_brand(self, brand: str) -> bool:
        """判断 POI 是否就是用户问的那一家（品牌名匹配）。

        两处证据：``type`` 小类层级、POI 名称本身。
        两者都不命中才算"附近没有这家店"——绝不用同类商家冒充。
        """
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


@dataclass
class PoiDetail:
    """POI 详情，包含坐标与营业信息。"""

    id: str
    name: str
    location: str
    address: str
    business_area: str = ""
    city: str = ""
    type: str = ""
    alias: str = ""
    biz_ext: dict[str, Any] = field(default_factory=dict)

    @property
    def lng(self) -> float | None:
        return _parse_coord(self.location, 0)

    @property
    def lat(self) -> float | None:
        return _parse_coord(self.location, 1)

    @property
    def opening_hours(self) -> str:
        """营业时间。不同版本字段名不一致，逐个尝试。"""
        for key in ("opentime", "opening_hours", "business_time"):
            value = self.biz_ext.get(key)
            if value:
                return str(value)
        return ""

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


@dataclass
class RouteResult:
    """四种路径规划接口的统一返回结构。

    字段语义已归一化：

    - ``distance``：距离，**单位米**
    - ``duration``：耗时，**单位秒**
    - ``segments``：分段描述（公交场景为「步行 → 乘车 → 步行」的拆分）
    """

    mode: str
    distance: int
    duration: int
    segments: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def minutes(self) -> float:
        return self.duration / 60.0

    @property
    def km(self) -> float:
        return self.distance / 1000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "distance": self.distance,
            "duration": self.duration,
            "minutes": round(self.minutes, 1),
            "km": round(self.km, 2),
            "segments": self.segments,
        }


@dataclass
class ToolCall:
    """一次工具调用的完整记录，用于复现与核验。"""

    tool: str
    params: dict[str, Any]
    ok: bool
    result: Any = None
    error: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "params": self.params,
            "ok": self.ok,
            "result": self.result,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
        }


def _parse_coord(location: str, index: int) -> float | None:
    parts = location.split(",")
    if len(parts) != 2:
        return None
    try:
        return float(parts[index])
    except ValueError:
        return None


def _normalize_route(mode: str, payload: dict[str, Any]) -> RouteResult:
    """把四种路径规划接口的异构返回体归一化成 :class:`RouteResult`。

    步行/驾车：``route.paths[]`` → 取 ``distance`` / ``duration``
    骑行(v4)：``data.paths[]``   → 取 ``distance`` / ``duration``
    公交：``route.transits[]``   → 取 ``route.distance`` / ``transit.duration``
    """
    route = payload.get("route") or {}

    if mode == "bicycling":
        # v4 接口的数据挂在 data 下
        paths = (payload.get("data") or {}).get("paths") or []
        if not paths:
            raise AmapError("no bicycling path", infocode="NO_PATH")
        best = min(paths, key=lambda p: int(p.get("duration", 0)))
        return RouteResult(
            mode=mode,
            distance=int(best.get("distance", 0)),
            duration=int(best.get("duration", 0)),
            segments=list(best.get("steps") or []),
            raw=best,
        )

    if mode == "transit":
        transits = route.get("transits") or []
        if not transits:
            raise AmapError("no transit route", infocode="NO_PATH")
        best = min(transits, key=lambda t: int(t.get("duration", 0)))
        segments: list[dict[str, Any]] = []
        for segment in best.get("segments") or []:
            for kind in ("walking", "bus", "rail"):
                part = segment.get(kind)
                if not part:
                    continue
                segments.append(
                    {
                        "kind": kind,
                        "distance": int(part.get("distance", 0)),
                        "duration": int(part.get("duration", 0)),
                        "instruction": part.get("instruction", ""),
                    }
                )
        return RouteResult(
            mode=mode,
            distance=int(route.get("distance", 0)),
            duration=int(best.get("duration", 0)),
            segments=segments,
            raw=best,
        )

    # walking / driving
    paths = route.get("paths") or []
    if not paths:
        raise AmapError(f"no {mode} path", infocode="NO_PATH")
    best = min(paths, key=lambda p: int(p.get("duration", 0)))
    return RouteResult(
        mode=mode,
        distance=int(best.get("distance", 0)),
        duration=int(best.get("duration", 0)),
        segments=list(best.get("steps") or []),
        raw=best,
    )


class AmapClient:
    """高德 Web Service API 客户端，带重试、限流与调用记录。

    Args:
        api_key: 高德 Web 服务 API Key。为空时从环境变量
            ``AMAP_MAPS_API_KEY`` 读取。
        max_retries: 网络异常/限流时的重试次数。
        max_concurrency: 同时在途的请求数上限。
        qps: 令牌桶速率（次/秒）。高德个人 Key 的限制是 3 QPS，
            留余量默认取 2.5。设为 0 可关闭限流（仅用于本地调试）。
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        max_retries: int = 3,
        timeout: float = 15.0,
        max_concurrency: int = 6,
        qps: float = 2.5,
    ) -> None:
        self.api_key = api_key or os.environ.get("AMAP_MAPS_API_KEY", "")
        self.max_retries = max_retries
        self.timeout = timeout
        #: 并发调用上限。高德 Web 服务的 QPS 限制为 3 次/秒（个人 Key），
        #: 这里用令牌桶约束发起速率、信号量约束同时在途数量。
        self.max_concurrency = max_concurrency
        #: 令牌桶速率（次/秒）。高德限制为 3，留余量取 2.5。
        self.qps = qps
        self.calls: list[ToolCall] = []
        self._lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(max_concurrency)
        #: 令牌桶状态。容量取 1 秒的量，允许短时突发。
        self._bucket_capacity = max(1.0, qps)
        self._tokens = self._bucket_capacity
        self._bucket_updated = time.monotonic()
        self._bucket_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _acquire_token(self) -> None:
        """令牌桶限流：保证请求的**发起速率**不超过 ``qps``。

        用令牌桶而不是"相邻调用间隔"，原因有二：

        1. **间隔法会把线程完全串行化** —— 若在持锁状态下 sleep，
           6 个并发线程会退化成 1 个，等于没有并发。
           令牌桶只约束"发起时刻"的密度，线程拿到令牌后立刻释放锁去发请求，
           网络往返时间得以重叠。
        2. **允许突发** —— 桶有容量，可以攒出短时突发而不必硬性排队。

        高德 Web 服务对个人 Key 的限制是 3 QPS。这里默认 3.0，
        并留出余量（实际用 2.5）以避免边界抖动被限流。
        """
        while True:
            with self._bucket_lock:
                now = time.monotonic()
                # 按经过时间补充令牌
                self._tokens = min(
                    self._bucket_capacity,
                    self._tokens + (now - self._bucket_updated) * self.qps,
                )
                self._bucket_updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                # 还差多少令牌 → 还要等多久
                deficit = 1.0 - self._tokens
                wait = deficit / self.qps
            # 等待期间不持锁，让其他线程继续
            time.sleep(min(wait, 0.5))

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        params = {k: v for k, v in params.items() if v not in ("", None)}
        params["key"] = self.api_key
        url = f"{AMAP_BASE}{path}?{urllib.parse.urlencode(params)}"

        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            self._acquire_token()
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "gaode-skill-harness/1.0"})
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                last_error = exc
                if attempt < self.max_retries - 1:
                    time.sleep(0.6 * (attempt + 1))
                continue

            if str(payload.get("status")) == "1" or str(payload.get("errcode")) == "0":
                return payload

            infocode = str(payload.get("infocode", ""))
            info = payload.get("info") or "unknown amap error"
            # QPS 超限是**可重试**的瞬时错误：并发下最容易触发。
            # 不重试会让候选被静默丢弃，是最坏的处理方式。
            if infocode in QPS_INFOCODES or "CUQPS" in info or "QPS" in info.upper():
                last_error = AmapError(info, infocode=infocode)
                if attempt < self.max_retries - 1:
                    time.sleep(self._retry_backoff(attempt))
                    continue
                raise AmapError(
                    f"{info} (已重试 {self.max_retries} 次仍超限)", infocode=infocode
                )
            # 其他业务错误（如 INVALID_USER_KEY）不重试。
            raise AmapError(info, infocode=infocode)

        raise AmapError(f"network failure after {self.max_retries} attempts: {last_error}")

    def _retry_backoff(self, attempt: int) -> float:
        """退避时长。限流类错误要退得久一点，给令牌桶时间补充令牌。"""
        base = 1.0 * (attempt + 1)
        return min(base + 1.0 / max(self.qps, 0.1), 5.0)

    def _record(self, tool: str, params: dict[str, Any], fn) -> Any:
        """记录一次调用（成功或失败）。

        并发安全：``calls`` 的追加在锁内完成，保证每次调用是一条完整记录。
        """
        started = time.monotonic()
        try:
            value = fn()
        except AmapError as exc:
            with self._lock:
                self.calls.append(
                    ToolCall(
                        tool=tool,
                        params=params,
                        ok=False,
                        error=f"{exc} (infocode={exc.infocode})",
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                    )
                )
            raise
        with self._lock:
            self.calls.append(
                ToolCall(
                    tool=tool,
                    params=params,
                    ok=True,
                    result=value,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
            )
        return value

    # ------------------------------------------------------------------
    # POI 搜索
    # ------------------------------------------------------------------
    def around_search(
        self,
        location: str,
        radius: str = "1000",
        keywords: str = "",
        *,
        offset: str = "20",
        page: str = "1",
        sortrule: str = "distance",
    ) -> list[Poi]:
        """``maps_around_search``：以起点为中心搜索周边 POI。

        返回的 POI **不含坐标**，需再调 :meth:`search_detail`。
        """
        params = {
            "location": location,
            "radius": radius,
            "keywords": keywords,
            "offset": offset,
            "page": page,
            "sortrule": sortrule,
        }
        payload = self._record(
            "maps_around_search",
            {"location": location, "radius": radius, "keywords": keywords},
            lambda: self._get("/v3/place/around", params),
        )
        return [Poi.from_raw(p) for p in payload.get("pois", [])]

    def text_search(
        self,
        keywords: str,
        city: str = "",
        *,
        offset: str = "20",
        page: str = "1",
        citylimit: str = "false",
    ) -> list[Poi]:
        """``maps_text_search``：按关键词搜索 POI，可限定城市。

        返回的 POI **不含坐标**。
        """
        params = {
            "keywords": keywords,
            "city": city,
            "offset": offset,
            "page": page,
            "citylimit": citylimit,
        }
        payload = self._record(
            "maps_text_search",
            {"keywords": keywords, "city": city},
            lambda: self._get("/v3/place/text", params),
        )
        return [Poi.from_raw(p) for p in payload.get("pois", [])]

    def search_detail(self, poi_id: str) -> PoiDetail:
        """``maps_search_detail``：查询 POI 详情，返回坐标与营业信息。"""
        payload = self._record(
            "maps_search_detail",
            {"id": poi_id},
            lambda: self._get("/v3/place/detail", {"id": poi_id}),
        )
        pois = payload.get("pois") or []
        if not pois:
            raise AmapError("poi detail empty", infocode="EMPTY")
        raw = pois[0]
        return PoiDetail(
            id=str(raw.get("id", "")),
            name=str(raw.get("name", "")),
            location=str(raw.get("location", "")),
            address=str(raw.get("address", "")),
            business_area=str(raw.get("business_area", "") or ""),
            city=str(raw.get("cityname", "") or ""),
            type=str(raw.get("type", "") or ""),
            alias=str(raw.get("alias", "") or ""),
            biz_ext=dict(raw.get("biz_ext") or {}),
        )

    # ------------------------------------------------------------------
    # 路径规划（四种出行方式）
    # ------------------------------------------------------------------
    def direction_walking(self, origin: str, destination: str) -> RouteResult:
        """``maps_direction_walking``：步行路径规划（100km 以内）。"""
        payload = self._record(
            "maps_direction_walking",
            {"origin": origin, "destination": destination},
            lambda: self._get("/v3/direction/walking", {"origin": origin, "destination": destination}),
        )
        return _normalize_route("walking", payload)

    def direction_bicycling(self, origin: str, destination: str) -> RouteResult:
        """``maps_bicycling``：骑行路径规划（500km 以内，v4 接口）。"""
        payload = self._record(
            "maps_bicycling",
            {"origin": origin, "destination": destination},
            lambda: self._get("/v4/direction/bicycling", {"origin": origin, "destination": destination}),
        )
        return _normalize_route("bicycling", payload)

    def direction_driving(self, origin: str, destination: str) -> RouteResult:
        """``maps_direction_driving``：驾车路径规划。"""
        payload = self._record(
            "maps_direction_driving",
            {"origin": origin, "destination": destination},
            lambda: self._get("/v3/direction/driving", {"origin": origin, "destination": destination}),
        )
        return _normalize_route("driving", payload)

    def direction_transit(
        self,
        origin: str,
        destination: str,
        city: str = "",
        cityd: str = "",
    ) -> RouteResult:
        """``maps_direction_transit_integrated``：公共交通路径规划。

        跨城场景必须同时传 ``city`` 与 ``cityd``。
        """
        payload = self._record(
            "maps_direction_transit_integrated",
            {"origin": origin, "destination": destination, "city": city, "cityd": cityd},
            lambda: self._get(
                "/v3/direction/transit/integrated",
                {"origin": origin, "destination": destination, "city": city, "cityd": cityd},
            ),
        )
        return _normalize_route("transit", payload)

    # ------------------------------------------------------------------
    def geo(self, address: str, city: str = "") -> str:
        """``maps_geo``：地址 → 坐标，返回 ``"经度,纬度"``。"""
        payload = self._record(
            "maps_geo",
            {"address": address, "city": city},
            lambda: self._get("/v3/geocode/geo", {"address": address, "city": city}),
        )
        geocodes = payload.get("geocodes") or []
        if not geocodes:
            raise AmapError("geocode empty", infocode="EMPTY")
        return str(geocodes[0].get("location", ""))

    def regeocode(self, location: str) -> dict[str, Any]:
        """``maps_regeocode``：坐标 → 行政区地址。"""
        return self._record(
            "maps_regeocode",
            {"location": location},
            lambda: self._get("/v3/geocode/regeo", {"location": location}),
        )

    # ------------------------------------------------------------------
    def trace(self) -> list[dict[str, Any]]:
        """返回本次会话的完整调用记录。"""
        with self._lock:
            return [call.to_dict() for call in self.calls]

    # ------------------------------------------------------------------
    # 并发
    # ------------------------------------------------------------------
    def map_concurrent(
        self,
        fn: Callable[[T], Any],
        items: Iterable[T],
        *,
        max_workers: int | None = None,
    ) -> list[Any]:
        """并发执行 ``fn``，返回与 ``items`` **顺序一致**的结果列表。

        这是本项目最重要的性能优化点：候选的「查详情 + 规划路线」两轮调用
        彼此完全独立（只依赖起点坐标与各自的 POI id），串行执行时
        21 次调用 × ~4.7 秒 ≈ 99 秒；并发后实测 ≈ 26 秒（3.8x）。

        之所以能并发而不出错：所有被并发的调用都**只读**同一个起点，
        没有共享可变状态；调用记录在锁内追加，轨迹依然完整。

        三道约束共同保证既快又不被限流：
        1. **信号量**（``max_concurrency``）限制同时在途的请求数；
        2. **令牌桶**（``qps``）限制请求的发起速率；
        3. **QPS 错误重试**（infocode 10021）在客户端被识别并退避重试。

        失败的处理与串行版本一致：抛 ``AmapError`` 的项返回 ``None``，
        由调用方决定如何归因（跳过该候选 / 记入 notes）。
        """
        items = list(items)
        if not items:
            return []
        if len(items) == 1:
            return [self._safe_call(fn, items[0])]

        workers = max_workers or self.max_concurrency

        def _guarded(item: T) -> Any:
            # 信号量：限制同时在途的请求数
            with self._semaphore:
                return self._safe_call(fn, item)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_guarded, items))

    @staticmethod
    def _safe_call(fn: Callable[[T], Any], item: T) -> Any:
        """执行一次调用，失败返回 ``None`` 而不是中断整批。"""
        try:
            return fn(item)
        except AmapError:
            return None
