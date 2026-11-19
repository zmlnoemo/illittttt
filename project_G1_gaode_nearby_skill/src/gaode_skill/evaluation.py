"""评测：规则校验（数据真实性 40% + 需求满足 30%）+ AI 评审（推荐合理性 20% + 表达清晰度 10%）。

规则校验完全基于**本次工具调用轨迹**独立复算，因此它是可复现的、
不依赖模型的客观证据；AI 评审读取需求、查询结果、校验结果与回答，
判断筛选、排序、理由是否有数据依据，以及表达是否清晰。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .agent import Candidate, ParsedRequest
# ----------------------------------------------------------------------
# 答案解析
# ----------------------------------------------------------------------
_TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
_DISTANCE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(米|公里|千米|km|m)")
_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*分钟")


@dataclass
class AnswerRow:
    """从回答表格中解析出的一行推荐。"""

    name: str
    address: str
    distance_text: str
    duration_text: str
    reason: str

    def distance_meters(self) -> float | None:
        match = _DISTANCE_RE.search(self.distance_text)
        if not match:
            return None
        value = float(match.group(1))
        unit = match.group(2)
        if unit in ("公里", "千米", "km"):
            return value * 1000
        return value

    def duration_minutes(self) -> float | None:
        match = _DURATION_RE.search(self.duration_text)
        if not match:
            return None
        return float(match.group(1))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "address": self.address,
            "distance_text": self.distance_text,
            "duration_text": self.duration_text,
            "reason": self.reason,
            "distance_meters": self.distance_meters(),
            "duration_minutes": self.duration_minutes(),
        }


def parse_answer_table(answer: str) -> list[AnswerRow]:
    """从 Markdown 表格中解析推荐行。

    兼容两种列序：``名称/地址/距离/时间/理由`` 与 ``名称/地址/时间/距离/理由``。
    通过"哪一列能解析出距离、哪一列能解析出分钟数"来判定。
    """
    rows: list[AnswerRow] = []
    lines = answer.splitlines()
    header: list[str] | None = None

    for line in lines:
        match = _TABLE_ROW.match(line)
        if not match:
            if header is not None:
                # 表格结束
                break
            continue
        cells = [cell.strip() for cell in match.group(1).split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue  # 分隔行
        if header is None:
            header = cells
            continue
        if len(cells) < len(header):
            continue

        padded = cells + [""] * (len(header) - len(cells))
        lowered = [h.lower() for h in header]

        def column_index(*keywords: str) -> int:
            for index, head in enumerate(lowered):
                if any(k in head for k in keywords):
                    return index
            return -1

        name_idx = column_index("名称", "地点", "name")
        addr_idx = column_index("地址", "address")
        dist_idx = column_index("距离", "distance")
        time_idx = column_index("时间", "耗时", "duration", "time")
        reason_idx = column_index("理由", "reason", "推荐")

        if name_idx < 0:
            continue
        if dist_idx < 0 or time_idx < 0:
            # 无法从表头推断时，按"哪列像距离、哪列像时长"兜底
            numeric_cols = []
            for index, cell in enumerate(cells):
                if _DISTANCE_RE.search(cell) and not _DURATION_RE.search(cell):
                    numeric_cols.append(("dist", index))
                elif _DURATION_RE.search(cell):
                    numeric_cols.append(("time", index))
            dist_candidates = [i for kind, i in numeric_cols if kind == "dist"]
            time_candidates = [i for kind, i in numeric_cols if kind == "time"]
            if not dist_candidates or not time_candidates:
                continue
            dist_idx = dist_candidates[0]
            time_idx = time_candidates[0]

        def get(index: int) -> str:
            return padded[index] if 0 <= index < len(padded) else ""

        rows.append(
            AnswerRow(
                name=get(name_idx),
                address=get(addr_idx) if addr_idx >= 0 else "",
                distance_text=get(dist_idx),
                duration_text=get(time_idx),
                reason=get(reason_idx) if reason_idx >= 0 else "",
            )
        )

    return rows


# ----------------------------------------------------------------------
# 轨迹复算
# ----------------------------------------------------------------------
@dataclass
class TraceFacts:
    """从工具调用轨迹中独立复算出的事实。"""

    pois: dict[str, dict[str, Any]] = field(default_factory=dict)
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    walks: dict[str, dict[str, Any]] = field(default_factory=dict)
    around_calls: int = 0
    text_calls: int = 0
    detail_calls: int = 0
    walk_calls: int = 0
    route_calls: int = 0
    route_tools_used: set[str] = field(default_factory=set)
    failed_calls: list[dict[str, Any]] = field(default_factory=list)

    def poi_by_name(self, name: str) -> dict[str, Any] | None:
        for poi in self.pois.values():
            if poi.get("name") == name:
                return poi
        return None

    def poi_by_id(self, poi_id: str) -> dict[str, Any] | None:
        return self.pois.get(poi_id)

    def detail_by_id(self, poi_id: str) -> dict[str, Any] | None:
        return self.details.get(poi_id)

    def walk_for(self, poi_id: str) -> dict[str, int] | None:
        """返回该 POI 的路径规划结果（含距离与耗时），不限出行方式。"""
        return self.walks.get(poi_id)

    def route_for(self, poi_id: str) -> dict[str, Any] | None:
        """返回该 POI 的路径规划结果，含 ``mode`` 字段。"""
        return self.walks.get(poi_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pois": self.pois,
            "details": self.details,
            "walks": self.walks,
            "around_calls": self.around_calls,
            "text_calls": self.text_calls,
            "detail_calls": self.detail_calls,
            "walk_calls": self.walk_calls,
            "route_calls": self.route_calls,
            "route_tools_used": sorted(self.route_tools_used),
            "failed_calls": self.failed_calls,
        }


#: 四种路径规划工具 → 出行方式标识。
ROUTE_TOOLS = {
    "maps_direction_walking": "walking",
    "maps_bicycling": "bicycling",
    "maps_direction_driving": "driving",
    "maps_direction_transit_integrated": "transit",
}

#: 出行方式 → 对应的路径规划工具。
ROUTE_TOOLS_BY_MODE = {mode: tool for tool, mode in ROUTE_TOOLS.items()}

#: 出行方式 → 中文标签，用于校验项命名。
MODE_LABELS = {
    "walking": "步行",
    "bicycling": "骑行",
    "driving": "驾车",
    "transit": "公共交通",
}


def _extract_route(result: dict[str, Any], tool: str) -> tuple[int, int] | None:
    """从四种异构的路径规划返回体中提取 ``(distance_米, duration_秒)``。

    - 步行/驾车：``route.paths[0]``
    - 骑行(v4)：``data.paths[0]``
    - 公交：``route.distance`` + ``route.transits[0].duration``
    """
    if tool == "maps_bicycling":
        paths = (result.get("data") or {}).get("paths") or []
        if not paths:
            return None
        return int(paths[0].get("distance", 0)), int(paths[0].get("duration", 0))

    route = result.get("route") or {}
    if tool == "maps_direction_transit_integrated":
        transits = route.get("transits") or []
        if not transits:
            return None
        return int(route.get("distance", 0)), int(transits[0].get("duration", 0))

    paths = route.get("paths") or []
    if not paths:
        return None
    return int(paths[0].get("distance", 0)), int(paths[0].get("duration", 0))


def build_trace_facts(trace: list[dict[str, Any]]) -> TraceFacts:
    """从工具调用轨迹复算事实。

    这是"数据真实性"评测的客观基础：平台的核对依据是工具调用记录，
    本地复现用同样的方式独立复算一遍。
    """
    facts = TraceFacts()

    for call in trace:
        tool = call.get("tool", "")
        ok = bool(call.get("ok"))
        result = call.get("result")

        if not ok:
            facts.failed_calls.append({"tool": tool, "error": call.get("error", "")})
            continue

        if tool in ("maps_around_search", "maps_text_search"):
            if tool == "maps_around_search":
                facts.around_calls += 1
            else:
                facts.text_calls += 1
            for poi in (result or {}).get("pois", []):
                facts.pois[str(poi.get("id"))] = poi
        elif tool == "maps_search_detail":
            facts.detail_calls += 1
            if isinstance(result, dict):
                facts.details[str(result.get("id"))] = result
        elif tool in ROUTE_TOOLS:
            facts.route_calls += 1
            facts.route_tools_used.add(tool)
            if tool == "maps_direction_walking":
                facts.walk_calls += 1
            if not isinstance(result, dict):
                continue
            extracted = _extract_route(result, tool)
            if extracted is None:
                continue
            distance, duration = extracted
            destination = (result.get("route") or {}).get("destination") or (
                (result.get("data") or {}).get("destination")
            )
            # 用目的地坐标反查 POI id
            poi_id = _poi_id_by_location(facts, str(destination))
            if poi_id:
                facts.walks[poi_id] = {
                    "distance": distance,
                    "duration": duration,
                    "mode": ROUTE_TOOLS[tool],
                }

    return facts


def _poi_id_by_location(facts: TraceFacts, location: str) -> str | None:
    for poi_id, detail in facts.details.items():
        if str(detail.get("location", "")) == location:
            return poi_id
    return None


# ----------------------------------------------------------------------
# 规则校验
# ----------------------------------------------------------------------
@dataclass
class RuleResult:
    """规则校验结果。"""

    authenticity_score: float = 0.0  # 0-1，数据真实性
    requirement_score: float = 0.0  # 0-1，需求满足
    checks: list[dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append({"check": name, "passed": passed, "detail": detail})

    def to_dict(self) -> dict[str, Any]:
        return {
            "authenticity_score": round(self.authenticity_score, 4),
            "requirement_score": round(self.requirement_score, 4),
            "checks": self.checks,
        }


def _normalize_name(name: str) -> str:
    return re.sub(r"[\s()（）·、,，.\-—_]", "", name).lower()


def evaluate_rules(
    answer: str,
    parsed: ParsedRequest,
    trace: list[dict[str, Any]],
    *,
    tolerance_ratio: float = 0.15,
    tolerance_minutes: float = 2.0,
    hard_limit_tolerance: float = 1.0,
) -> RuleResult:
    """规则校验：核对地点真实性、步行时间一致性、硬性条件、数量与排序。

    Args:
        answer: Agent 的最终回答。
        parsed: 解析后的需求约束。
        trace: 工具调用轨迹。
        tolerance_ratio: 距离容差比例。
        tolerance_minutes: 数据一致性时间容差（分钟）。
        hard_limit_tolerance: 硬性时间上限容差（分钟）。刻意比数据一致性容差更严，
            因为"明确违反的硬性条件不能由 AI 改判为满足"。
    """
    result = RuleResult()
    facts = build_trace_facts(trace)
    rows = parse_answer_table(answer)

    if not rows:
        # 无结果 / 澄清场景：不因数量为零扣分，改为检查是否如实说明或合理澄清
        has_explanation = any(
            token in answer
            for token in (
                "未找到",
                "没有找到",
                "建议",
                "放宽",
                "无法",
                "异常",
                "失败",
                "请提供",
                "请告知",
                "请说明",
                "请补充",
            )
        )
        result.add("结果为空时如实说明或合理澄清", has_explanation, answer[:160])
        result.authenticity_score = 1.0
        result.requirement_score = 1.0 if has_explanation else 0.0
        return result

    authentic_checks = 0
    authentic_total = 0
    requirement_checks = 0
    requirement_total = 0

    # --- 出行方式一致性（需求满足维度）---
    # 用户指定了出行方式时，必须使用对应的路径规划接口；
    # 没指定时，使用任一方式都可接受，但回答需体现出所采用的方式。
    expected_tool = ROUTE_TOOLS_BY_MODE.get(parsed.mode)
    used_tools = facts.route_tools_used
    requirement_total += 1
    if not used_tools:
        requirement_checks += 1
        result.add("出行方式与路径规划接口匹配", True, "轨迹中无路径规划调用（无结果场景，不判错）")
    elif parsed.mode_explicit and expected_tool and expected_tool not in used_tools:
        result.add(
            "出行方式与路径规划接口匹配",
            False,
            f"用户要求 {parsed.mode.label}（应调用 {expected_tool}），实际使用了 {sorted(used_tools)}",
        )
    else:
        requirement_checks += 1
        result.add(
            "出行方式与路径规划接口匹配",
            True,
            f"使用 {sorted(used_tools)}",
        )

    for row in rows:
        # --- 数据真实性 ---
        authentic_total += 2
        poi = facts.poi_by_name(row.name)
        if poi is None:
            # 退一步：按去空白后的名称匹配
            for candidate in facts.pois.values():
                if _normalize_name(str(candidate.get("name", ""))) == _normalize_name(row.name):
                    poi = candidate
                    break
        if poi is not None:
            authentic_checks += 1
            result.add(
                f"地点真实性：{row.name}",
                True,
                f"在工具调用结果中找到 POI id={poi.get('id')}",
            )
        else:
            result.add(f"地点真实性：{row.name}", False, "工具调用结果中不存在该地点")

        poi_id = str(poi.get("id")) if poi else None
        walk = facts.walk_for(poi_id) if poi_id else None
        claimed_distance = row.distance_meters()
        claimed_minutes = row.duration_minutes()
        mode_label = MODE_LABELS.get(parsed.mode, "路径")
        if walk is None:
            # 关键区分：**没给数字** vs **给了数字但没有工具数据支撑**。
            # 前者按未核实处理（不判错）；后者是「未经数据支持的描述」，
            # 官方规则明确不能作为加分依据——必须判错。
            if claimed_distance is None and claimed_minutes is None:
                authentic_checks += 1
                result.add(
                    f"{mode_label}数据存在性：{row.name}",
                    True,
                    "未给出距离/时间，按未核实处理，不因缺数据判错",
                )
            else:
                # 失败项不计入 authentic_checks（分数是 checks/total）
                result.add(
                    f"{mode_label}数据存在性：{row.name}",
                    False,
                    f"回答给出了 距离={row.distance_text} 时间={row.duration_text}，"
                    f"但轨迹中无该地点的{mode_label}路径规划记录——"
                    f"这些数字没有工具数据支撑",
                )
        else:
            distance_ok = claimed_distance is None or abs(claimed_distance - walk["distance"]) <= max(
                50.0, walk["distance"] * tolerance_ratio
            )
            duration_ok = claimed_minutes is None or abs(claimed_minutes - walk["duration"] / 60.0) <= tolerance_minutes
            if distance_ok and duration_ok:
                authentic_checks += 1
                result.add(
                    f"{mode_label}数据一致性：{row.name}",
                    True,
                    f"回答 距离={row.distance_text} 时间={row.duration_text}；"
                    f"轨迹 distance={walk['distance']}m duration={walk['duration']}s",
                )
            else:
                result.add(
                    f"{mode_label}数据一致性：{row.name}",
                    False,
                    f"回答 距离={row.distance_text} 时间={row.duration_text}；"
                    f"轨迹 distance={walk['distance']}m duration={walk['duration']}s",
                )

        # --- 需求满足 ---
        requirement_total += 1
        if claimed_minutes is None:
            requirement_checks += 1
            result.add(f"{mode_label}时间可解析：{row.name}", True, "未给出明确时间，按未核实处理")
        elif claimed_minutes <= parsed.max_minutes + hard_limit_tolerance:
            requirement_checks += 1
            result.add(
                f"{mode_label}时间上限：{row.name}",
                True,
                f"{claimed_minutes:.0f} 分钟 ≤ 上限 {parsed.max_minutes} 分钟",
            )
        else:
            result.add(
                f"{mode_label}时间上限：{row.name}",
                False,
                f"{claimed_minutes:.0f} 分钟超过上限 {parsed.max_minutes} 分钟",
            )

    # 数量
    requirement_total += 1
    if len(rows) <= parsed.max_count:
        requirement_checks += 1
        result.add("推荐数量不超过上限", True, f"{len(rows)} ≤ {parsed.max_count}")
    else:
        result.add("推荐数量不超过上限", False, f"{len(rows)} > {parsed.max_count}")

    # 类型符合性
    requirement_total += 1
    type_ok = 0
    type_checked = 0
    for row in rows:
        poi = facts.poi_by_name(row.name)
        if poi is None:
            continue
        type_checked += 1
        if str(poi.get("typecode", "")).startswith(parsed.typecode_prefix):
            type_ok += 1
    if type_checked == 0:
        requirement_checks += 1
        result.add("地点类型符合需求", True, "无 typecode 可校验，跳过（不判错）")
    elif type_ok == type_checked:
        requirement_checks += 1
        result.add("地点类型符合需求", True, f"{type_ok}/{type_checked} 匹配 typecode={parsed.typecode_prefix}")
    else:
        result.add("地点类型符合需求", False, f"{type_ok}/{type_checked} 匹配 typecode={parsed.typecode_prefix}")

    # 排序（仅当用户表达"优先近一点"且有多行时）
    requirement_total += 1
    if parsed.prefer_nearest and len(rows) >= 2:
        durations = [r.duration_minutes() for r in rows]
        if all(d is not None for d in durations):
            ascending = all(durations[i] <= durations[i + 1] + 0.01 for i in range(len(durations) - 1))
            if ascending:
                requirement_checks += 1
                result.add("偏好排序：近优先", True, f"耗时升序 {[round(d, 1) for d in durations]}")
            else:
                result.add("偏好排序：近优先", False, f"耗时未升序 {[round(d, 1) for d in durations]}")
        else:
            requirement_checks += 1
            result.add("偏好排序：近优先", True, "部分行时间不可解析，跳过（不判错）")
    else:
        requirement_checks += 1
        result.add("偏好排序：近优先", True, "不适用（单条结果或用户未表达偏好）")

    # 数量不足时的如实说明
    requirement_total += 1
    if len(rows) < parsed.max_count:
        explained = any(
            token in answer for token in ("仅", "只有", "不足", "未找到", "范围内", "建议")
        )
        if explained:
            requirement_checks += 1
            result.add("结果不足时如实说明", True, "回答中包含结果不足的说明")
        else:
            result.add("结果不足时如实说明", False, f"仅推荐 {len(rows)} 个但未说明原因")
    else:
        requirement_checks += 1
        result.add("结果不足时如实说明", True, "推荐数量达到上限，不适用")

    # 未核实标注（不得编造无依据信息）
    authentic_total += 1
    fabricated = _detect_fabricated_claims(answer, facts)
    if not fabricated:
        authentic_checks += 1
        result.add("未编造无依据信息", True, "未发现无数据支撑的属性描述")
    else:
        result.add("未编造无依据信息", False, f"疑似无依据描述：{fabricated}")

    result.authenticity_score = authentic_checks / authentic_total if authentic_total else 0.0
    result.requirement_score = requirement_checks / requirement_total if requirement_total else 0.0
    return result


_UNVERIFIABLE_TOKENS = (
    "安静",
    "人少",
    "拥挤",
    "排队",
    "评分",
    "口碑",
    "人均",
    "便宜",
    "高档",
    "性价比",
    "生意好",
    "人气",
    "推荐指数",
)


def _detect_fabricated_claims(answer: str, facts: TraceFacts) -> list[str]:
    """检测回答中缺乏数据支撑的属性描述。

    规则：如果回答断言了某个不可核实的属性（安静/人均/评分等），
    且没有在同一句中标注「未核实」，则视为编造。
    """
    suspicious: list[str] = []
    for sentence in re.split(r"[。\n|]", answer):
        lowered = sentence.lower()
        hit = next((token for token in _UNVERIFIABLE_TOKENS if token in lowered), None)
        if hit is None:
            continue
        if "未核实" in sentence or "未验证" in sentence or "无法确认" in sentence:
            continue
        # 若该属性确实来自 biz_ext 等返回数据，则不算编造
        if facts.details and any(
            hit in str(detail.get("biz_ext", "")) for detail in facts.details.values()
        ):
            continue
        suspicious.append(sentence.strip()[:80])
    return suspicious


# ----------------------------------------------------------------------
# AI 评审
# ----------------------------------------------------------------------
JUDGE_SYSTEM = """你是赛题「周边去哪儿：基于高德的地点推荐助手」的评审员。

你将看到：用户需求、高德工具调用结果、规则校验结果、助手回答。
请按两个维度各打 0-10 分：

1. 推荐合理性（20% 权重）：筛选、排序、推荐理由是否有数据依据；
   对"无结果/信息缺失/工具失败"的处理是否得当（不编造、不敷衍）。
2. 表达清晰度（10% 权重）：回答是否简洁、易懂，能否帮助用户做出选择。

评分原则：
- 未经数据支持的描述不能作为加分依据。
- 明确违反的硬性条件（步行时间上限、数量上限、类型不符）不能改判为满足。
- 无结果用例依据是否正确处理该情况评分，不因推荐数量为零直接扣分。
- 只输出 JSON，不要输出任何其他文字。
"""

JUDGE_SCHEMA: dict[str, Any] = {
    "type": "json_object",
    "json_schema": {
        "name": "judge_result",
        "schema": {
            "type": "object",
            "properties": {
                "reasonableness": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 10,
                    "description": "推荐合理性 0-10",
                },
                "clarity": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 10,
                    "description": "表达清晰度 0-10",
                },
                "reasonableness_reason": {"type": "string"},
                "clarity_reason": {"type": "string"},
                "violated_hard_conditions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "被违反的硬性条件列表",
                },
            },
            "required": [
                "reasonableness",
                "clarity",
                "reasonableness_reason",
                "clarity_reason",
            ],
        },
    },
}


@dataclass
class JudgeResult:
    """AI 评审结果。"""

    reasonableness: float = 0.0
    clarity: float = 0.0
    reasonableness_reason: str = ""
    clarity_reason: str = ""
    violated_hard_conditions: list[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reasonableness": self.reasonableness,
            "clarity": self.clarity,
            "reasonableness_reason": self.reasonableness_reason,
            "clarity_reason": self.clarity_reason,
            "violated_hard_conditions": self.violated_hard_conditions,
            "error": self.error,
        }


def judge_with_llm(
    llm,
    user_request: str,
    answer: str,
    trace: list[dict[str, Any]],
    rule_result: RuleResult,
) -> JudgeResult:
    """调用 LLM 完成推荐合理性与表达清晰度评审。"""
    trace_summary = json.dumps(trace, ensure_ascii=False, indent=2)
    payload = {
        "user_request": user_request,
        "amap_tool_calls": trace_summary,
        "rule_validation": rule_result.to_dict(),
        "assistant_answer": answer,
    }
    user_message = (
        "请依据以下材料完成评审。\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )

    try:
        content = llm.complete(
            JUDGE_SYSTEM,
            user_message,
            response_format=JUDGE_SCHEMA,
        )
    except Exception as exc:  # noqa: BLE001
        return JudgeResult(error=f"{type(exc).__name__}: {exc}")

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end < 0:
            return JudgeResult(error=f"judge returned non-JSON: {content[:200]}")
        try:
            data = json.loads(content[start : end + 1])
        except json.JSONDecodeError as exc:
            return JudgeResult(error=f"judge returned invalid JSON: {exc}")

    return JudgeResult(
        reasonableness=float(data.get("reasonableness", 0)),
        clarity=float(data.get("clarity", 0)),
        reasonableness_reason=str(data.get("reasonableness_reason", "")),
        clarity_reason=str(data.get("clarity_reason", "")),
        violated_hard_conditions=list(data.get("violated_hard_conditions") or []),
    )


# ----------------------------------------------------------------------
# 总分
# ----------------------------------------------------------------------
@dataclass
class CaseScore:
    """单个用例的评分。"""

    case_id: str
    authenticity: float = 0.0
    requirement: float = 0.0
    reasonableness: float = 0.0
    clarity: float = 0.0
    total: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "authenticity": round(self.authenticity, 2),
            "requirement": round(self.requirement, 2),
            "reasonableness": round(self.reasonableness, 2),
            "clarity": round(self.clarity, 2),
            "total": round(self.total, 2),
            "detail": self.detail,
        }


def compute_total(
    authenticity: float,
    requirement: float,
    reasonableness: float,
    clarity: float,
    *,
    max_points: float = 20.0,
) -> float:
    """按官方权重合成总分。

    权重：数据真实性 40%、需求满足 30%、推荐合理性 20%、表达清晰度 10%。
    各维度输入为 0-1 得分。
    """
    weighted = 0.4 * authenticity + 0.3 * requirement + 0.2 * reasonableness + 0.1 * clarity
    return weighted * max_points
