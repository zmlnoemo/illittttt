"""工具定义与调度：把 SKILL.md 的流程跑在真实高德 MCP 契约之上。

本模块提供两种执行器：

* :class:`SkillAgent` —— 由 LLM 读取 SKILL.md 指令后自主决定工具调用顺序，
  贴近评测平台的实际行为。
* :class:`ReferenceExecutor` —— 确定性流程实现（解析 → 周边搜索 → 详情
  → 步行路线 → 筛选排序 → 渲染），用于回归测试与基线对照。

两者共用同一套工具 schema，因此产出的调用轨迹可直接比对。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .amap_client import AmapClient, AmapError, POI_TYPECODES
from .llm import ChatLLM, LLMError, ToolSpec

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
            "返回 paths[].distance 单位为米，paths[].duration 单位为秒。"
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
                path = self.client.direction_walking(
                    origin=arguments.get("origin", ""),
                    destination=arguments.get("destination", ""),
                )
                return json.dumps({"route": {"paths": [path.to_dict()]}}, ensure_ascii=False)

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
_WALK_MINUTES_PATTERN = re.compile(r"(\d+)\s*(?:分钟|分|min\b)")
_WALK_HOURS_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:小时|hour|hr\b)")
_HALF_HOUR_PATTERN = re.compile(r"(?:半|半个)\s*(?:小时|hour|hr)")
_QUARTER_HOUR_PATTERN = re.compile(r"(?:一刻钟|15\s*分钟)")
_COUNT_PATTERN = re.compile(r"(?:推荐|最多|前|只要|要)\s*(\d+)\s*(?:家|个|条)")
_COORD_PATTERN = re.compile(r"(\d{2,3}\.\d{3,6})\s*[,，]\s*(\d{2,3}\.\d{3,6})")
_CITY_PATTERN = re.compile(r"(?:我在|我在位于|位于|在)([\u4e00-\u9fa5]{2,8}?)(?:市|省)?")


@dataclass
class ParsedRequest:
    """从自然语言需求中解析出的结构化约束。"""

    raw: str
    category: str = ""
    typecode_prefix: str = ""
    origin: str = ""
    city: str = ""
    max_minutes: int = 15
    max_count: int = 3
    prefer_nearest: bool = True
    address_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "category": self.category,
            "typecode_prefix": self.typecode_prefix,
            "origin": self.origin,
            "city": self.city,
            "max_minutes": self.max_minutes,
            "max_count": self.max_count,
            "prefer_nearest": self.prefer_nearest,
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


def parse_request(text: str) -> ParsedRequest:
    """把自然语言需求解析为结构化约束。

    解析失败时返回的 ``category`` 为空字符串，调用方应据此向用户澄清。
    """
    request = ParsedRequest(raw=text)

    coord = _COORD_PATTERN.search(text)
    if coord:
        request.origin = f"{coord.group(1)},{coord.group(2)}"

    minutes = _WALK_MINUTES_PATTERN.search(text)
    hours = _WALK_HOURS_PATTERN.search(text)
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

    for alias, typecode in CATEGORY_ALIASES:
        if alias in text:
            request.category = alias
            request.typecode_prefix = typecode
            break

    if not request.origin:
        city = _CITY_PATTERN.search(text)
        if city:
            request.city = city.group(1)
            request.address_hint = city.group(1)

    return request


def radius_for(minutes: int) -> int:
    """按步行时间上限推算周边搜索半径（米）。

    采用 80 米/分钟步速 × 1.4 绕路系数；上限 3000 米以符合高德接口约束。
    """
    computed = int(round(minutes * 80 * 1.4))
    return max(200, min(3000, computed))


# ----------------------------------------------------------------------
# 确定性执行器
# ----------------------------------------------------------------------
@dataclass
class Candidate:
    """一个已通过类型校验、已获坐标、已算步行路线的候选地点。"""

    poi_id: str
    name: str
    address: str
    typecode: str
    location: str
    business_area: str = ""
    opening_hours: str = ""
    walk_distance: int = 0
    walk_duration: int = 0
    step_summary: str = ""

    @property
    def walk_minutes(self) -> float:
        return self.walk_duration / 60.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "poi_id": self.poi_id,
            "name": self.name,
            "address": self.address,
            "typecode": self.typecode,
            "location": self.location,
            "business_area": self.business_area,
            "opening_hours": self.opening_hours,
            "walk_distance": self.walk_distance,
            "walk_duration": self.walk_duration,
            "walk_minutes": round(self.walk_minutes, 1),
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

        if not parsed.typecode_prefix:
            notes.append("未解析到地点类别，需要澄清。")
            return ExecutionResult(
                answer="想找哪一类地方？（例如：咖啡馆、餐厅、公园、药店、书店）",
                parsed=parsed.to_dict(),
                trace=self.client.trace(),
                notes=notes,
                status="needs_clarification",
            )

        radius = radius_for(parsed.max_minutes)

        # 步骤 1：周边搜索
        pois = self.client.around_search(
            location=parsed.origin,
            radius=str(radius),
            keywords=parsed.category,
        )
        if len(pois) < 4:
            notes.append(f"周边搜索仅返回 {len(pois)} 个候选，补充关键词搜索。")
            pois = pois + self.client.text_search(
                keywords=parsed.category,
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

        matched = [p for p in pois if p.matches(parsed.typecode_prefix)]
        if not matched:
            notes.append("无类型匹配的候选。")
        matched = matched[: self.max_candidates]

        # 步骤 3：补齐坐标 + 步骤 4：步行路线
        candidates: list[Candidate] = []
        limit_seconds = parsed.max_minutes * 60
        for poi in matched:
            try:
                detail = self.client.search_detail(poi.id)
            except AmapError:
                continue
            if not detail.location:
                continue
            try:
                path = self.client.direction_walking(parsed.origin, detail.location)
            except AmapError:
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
                walk_distance=path.distance,
                walk_duration=path.duration,
                step_summary=_summarize_steps(path.steps),
            )
            # 硬性条件：步行时间必须来自路线查询结果
            if candidate.walk_duration <= limit_seconds:
                candidates.append(candidate)

        # 步骤 5：排序（默认按步行耗时升序）
        candidates.sort(key=lambda c: (c.walk_duration, c.walk_distance))
        selected = candidates[: parsed.max_count]

        if len(selected) < parsed.max_count:
            notes.append(
                f"满足 {parsed.max_minutes} 分钟步行限制的候选仅 {len(selected)} 个，少于期望的 {parsed.max_count} 个。"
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


def _summarize_steps(steps: list[dict[str, Any]]) -> str:
    """从路线分步中提取一句简短的行走指引。"""
    if not steps:
        return ""
    parts: list[str] = []
    for step in steps[:3]:
        instruction = str(step.get("instruction", "")).strip()
        if instruction:
            parts.append(instruction)
    return "；".join(parts)


def _format_distance(meters: int) -> str:
    if meters < 1000:
        return f"{meters} 米"
    return f"{meters / 1000:.1f} 公里"


def _reason(candidate: Candidate, limit_minutes: int) -> str:
    """生成只基于已有数据的推荐理由。"""
    slack = limit_minutes - candidate.walk_minutes
    reasons: list[str] = []
    if slack >= 3:
        reasons.append(f"步行 {candidate.walk_minutes:.0f} 分钟，在 {limit_minutes} 分钟上限内余量较充足")
    else:
        reasons.append(f"步行 {candidate.walk_minutes:.0f} 分钟，符合 {limit_minutes} 分钟以内的要求")
    if candidate.business_area:
        reasons.append(f"位于{candidate.business_area}")
    if candidate.opening_hours:
        reasons.append(f"营业时间 {candidate.opening_hours}")
    if candidate.step_summary:
        reasons.append(candidate.step_summary)
    return "；".join(reasons) if reasons else "步行时间符合要求"


def render_answer(
    parsed: ParsedRequest,
    selected: list[Candidate],
    notes: list[str],
) -> str:
    """按 SKILL.md 规定的格式渲染回答。"""
    if not selected:
        lines = [
            f"以起点 {parsed.origin} 为中心，在 {parsed.max_minutes} 分钟步行范围内"
            f"未找到符合条件的「{parsed.category}」。",
            "",
            "建议：可以适当放宽步行时间上限，或换一个更宽泛的关键词再试一次。",
        ]
        if notes:
            lines.append("")
            lines.append("**说明**：" + "；".join(notes))
        return "\n".join(lines)

    lines = [
        f"根据你提供的起点（{parsed.origin}），以 {parsed.max_minutes} 分钟步行时间为限，"
        f"筛选出以下 {len(selected)} 家{parsed.category}：",
        "",
        "| # | 名称 | 地址 | 步行距离 | 步行时间 | 推荐理由 |",
        "|---|------|------|---------|---------|---------|",
    ]
    for index, candidate in enumerate(selected, start=1):
        lines.append(
            f"| {index} | {candidate.name} | {candidate.address or '（地址未返回）'} "
            f"| {_format_distance(candidate.walk_distance)} "
            f"| 约 {candidate.walk_minutes:.0f} 分钟 "
            f"| {_reason(candidate, parsed.max_minutes)} |"
        )

    lines.append("")
    lines.append("**说明**：步行距离与时间取自高德步行路径规划结果。")
    if notes:
        lines.append("；".join(notes) + "。")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# LLM 驱动的 Skill Agent
# ----------------------------------------------------------------------
SYSTEM_PROMPT = """你是一个周边地点推荐助手。你必须严格按照 SKILL.md 中描述的流程完成任务。

关键规则（不可违背）：
1. 只使用高德工具返回的数据，不得使用记忆中的信息。
2. 步行距离与时间必须来自 maps_direction_walking 的返回值，禁止用直线距离估算。
3. maps_around_search / maps_text_search 返回的 POI 不含坐标，必须先调
   maps_search_detail 获取 location，才能调 maps_direction_walking。
4. 超过用户步行时间上限的地点，不得列入符合条件的结果。
5. 安静程度、人均消费、排队情况、评分等信息若无数据支撑，不得编造，需标注「未核实」。
6. 推荐最多 3 个，数量不足时如实说明原因。
7. 工具调用失败时如实说明失败，不要重试超过 2 次。

最终以 Markdown 表格输出：名称、地址、步行距离、步行时间、推荐理由。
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
        max_tool_rounds: int = 14,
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
