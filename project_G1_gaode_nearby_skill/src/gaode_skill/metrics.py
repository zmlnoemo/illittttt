"""过程度量：从工具调用轨迹中提取可观测指标。

评测分两层：
- **结果层**：答案对不对（``evaluation.py`` 的规则校验 + LLM 评审）
- **过程层**：跑的过程健不健康（本模块）

过程层的价值：结果层只能告诉你「错了」，
过程层能告诉你「在哪一步错的」——这是定位问题的关键。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 路径规划类工具（含官方 v4 骑行接口的特殊命名）
ROUTE_TOOLS = {
    "maps_direction_walking",
    "maps_direction_driving",
    "maps_direction_transit_integrated",
    "maps_bicycling",
}

#: 出行方式 → 期望的路径规划工具
MODE_TO_ROUTE_TOOL = {
    "walking": "maps_direction_walking",
    "bicycling": "maps_bicycling",
    "driving": "maps_direction_driving",
    "transit": "maps_direction_transit_integrated",
}


@dataclass
class ProcessMetrics:
    """一次执行的进程度量。"""

    # -- 调用规模 --
    tool_calls: int = 0
    tool_kinds: int = 0
    unique_tools: list[str] = field(default_factory=list)

    # -- 成功率 --
    tool_ok: int = 0
    tool_failed: int = 0
    success_rate: float = 0.0

    # -- 耗时 --
    total_elapsed_ms: int = 0
    max_call_elapsed_ms: int = 0
    avg_call_elapsed_ms: float = 0.0
    #: 端到端墙钟耗时（含并发重叠）。与 total_elapsed_ms 的差额
    #: 就是并发带来的收益 —— 后者是各次调用耗时之和。
    wall_elapsed_ms: int = 0
    #: 慢调用的分位数（用户感知的是尾延迟，不是平均值）
    p50_call_elapsed_ms: int = 0
    p95_call_elapsed_ms: int = 0
    p99_call_elapsed_ms: int = 0
    #: 并发加速比：串行理论耗时 / 墙钟耗时。1.0 表示完全串行。
    concurrency_speedup: float = 1.0

    # -- 流程完整性 --
    route_calls: int = 0
    has_route_call: bool = False
    route_tool_used: str = ""
    mode_aligned: bool = True
    search_calls: int = 0
    detail_calls: int = 0

    # -- 失败明细 --
    failures: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_calls": self.tool_calls,
            "tool_kinds": self.tool_kinds,
            "unique_tools": self.unique_tools,
            "tool_ok": self.tool_ok,
            "tool_failed": self.tool_failed,
            "success_rate": round(self.success_rate, 4),
            "total_elapsed_ms": self.total_elapsed_ms,
            "max_call_elapsed_ms": self.max_call_elapsed_ms,
            "avg_call_elapsed_ms": round(self.avg_call_elapsed_ms, 1),
            "wall_elapsed_ms": self.wall_elapsed_ms,
            "p50_call_elapsed_ms": self.p50_call_elapsed_ms,
            "p95_call_elapsed_ms": self.p95_call_elapsed_ms,
            "p99_call_elapsed_ms": self.p99_call_elapsed_ms,
            "concurrency_speedup": round(self.concurrency_speedup, 2),
            "route_calls": self.route_calls,
            "has_route_call": self.has_route_call,
            "route_tool_used": self.route_tool_used,
            "mode_aligned": self.mode_aligned,
            "search_calls": self.search_calls,
            "detail_calls": self.detail_calls,
            "failures": self.failures,
        }


def _percentile(ordered: list[int], pct: int) -> int:
    """取分位数（线性插值，ordered 必须已排序）。"""
    if not ordered:
        return 0
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return int(round(ordered[lower] * (1 - weight) + ordered[upper] * weight))


def compute_process_metrics(
    trace: list[dict[str, Any]],
    *,
    expected_mode: str = "",
    wall_elapsed_ms: int = 0,
) -> ProcessMetrics:
    """从工具调用轨迹计算过程度量。

    Args:
        trace: ``AmapClient.trace()`` 的输出。
        expected_mode: 用户要求的出行方式（walking/bicycling/driving/transit）。
            给了才会校验「方式与所用接口是否对齐」。
        wall_elapsed_ms: 端到端墙钟耗时（含并发重叠）。给了才能算并发加速比。
    """
    metrics = ProcessMetrics()
    if not trace:
        return metrics

    metrics.tool_calls = len(trace)
    metrics.unique_tools = sorted({c.get("tool", "") for c in trace if c.get("tool")})
    metrics.tool_kinds = len(metrics.unique_tools)

    elapsed = []
    for call in trace:
        ok = bool(call.get("ok"))
        if ok:
            metrics.tool_ok += 1
        else:
            metrics.tool_failed += 1
            metrics.failures.append(
                {
                    "tool": call.get("tool", ""),
                    "error": str(call.get("error", ""))[:200],
                }
            )
        ms = int(call.get("elapsed_ms") or 0)
        elapsed.append(ms)

        tool = call.get("tool", "")
        if tool in ROUTE_TOOLS:
            metrics.route_calls += 1
            if not metrics.route_tool_used:
                metrics.route_tool_used = tool
        if tool in ("maps_around_search", "maps_text_search"):
            metrics.search_calls += 1
        if tool == "maps_search_detail":
            metrics.detail_calls += 1

    metrics.success_rate = metrics.tool_ok / metrics.tool_calls if metrics.tool_calls else 0.0
    metrics.total_elapsed_ms = sum(elapsed)
    metrics.max_call_elapsed_ms = max(elapsed) if elapsed else 0
    metrics.avg_call_elapsed_ms = metrics.total_elapsed_ms / len(elapsed) if elapsed else 0.0
    metrics.has_route_call = metrics.route_calls > 0
    metrics.wall_elapsed_ms = wall_elapsed_ms

    # 分位数：用户感知的是尾延迟，平均值会被大量快调用稀释。
    ordered = sorted(elapsed)
    metrics.p50_call_elapsed_ms = _percentile(ordered, 50)
    metrics.p95_call_elapsed_ms = _percentile(ordered, 95)
    metrics.p99_call_elapsed_ms = _percentile(ordered, 99)

    # 并发加速比：串行理论耗时（各次调用之和）/ 墙钟耗时。
    # 1.0 = 完全串行；>1 = 并发带来的收益。
    if wall_elapsed_ms > 0 and metrics.total_elapsed_ms > 0:
        metrics.concurrency_speedup = metrics.total_elapsed_ms / wall_elapsed_ms
    else:
        metrics.concurrency_speedup = 1.0

    if expected_mode:
        expected_tool = MODE_TO_ROUTE_TOOL.get(expected_mode, "")
        # 无结果场景不判错：没有路径调用是合理的
        metrics.mode_aligned = (not metrics.has_route_call) or (
            expected_tool in metrics.unique_tools
        )

    return metrics


@dataclass
class TokenUsage:
    """LLM token 用量（来自 OpenAI 兼容响应的 ``usage`` 字段）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0

    @classmethod
    def from_raw_calls(cls, raw_calls: list[dict[str, Any]]) -> "TokenUsage":
        """从 :attr:`ChatLLM.raw_calls` 汇总 token 用量。

        每个 raw_call 是 ``{"payload": ..., "response": ...}``。
        兼容三种字段命名：
        - OpenAI 兼容：``usage.prompt_tokens`` / ``usage.completion_tokens``
        - Anthropic：``usage.input_tokens`` / ``usage.output_tokens``
        - 部分网关只给 ``usage.total_tokens``
        """
        usage = cls()
        for raw in raw_calls:
            response = raw.get("response") or {}
            data = response.get("usage") or {}
            if not data:
                continue
            usage.calls += 1
            usage.prompt_tokens += int(
                data.get("prompt_tokens") or data.get("input_tokens") or 0
            )
            usage.completion_tokens += int(
                data.get("completion_tokens") or data.get("output_tokens") or 0
            )
            usage.total_tokens += int(
                data.get("total_tokens")
                or (
                    data.get("prompt_tokens") or data.get("input_tokens") or 0
                )
                + (
                    data.get("completion_tokens") or data.get("output_tokens") or 0
                )
            )
        return usage

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "calls": self.calls,
        }
