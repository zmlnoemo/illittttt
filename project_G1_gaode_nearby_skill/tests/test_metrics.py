"""过程度量（metrics.py）的单测。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from gaode_skill.metrics import (  # noqa: E402
    TokenUsage,
    compute_process_metrics,
)


def _call(tool: str, ok: bool = True, elapsed_ms: int = 10, error: str = "") -> dict:
    return {"tool": tool, "params": {}, "ok": ok, "error": error, "elapsed_ms": elapsed_ms}


class TestComputeProcessMetrics:
    def test_empty_trace(self):
        m = compute_process_metrics([])
        assert m.tool_calls == 0
        assert m.success_rate == 0.0
        assert m.has_route_call is False
        assert m.mode_aligned is True

    def test_counts_and_success_rate(self):
        trace = [
            _call("maps_around_search"),
            _call("maps_search_detail"),
            _call("maps_direction_walking", ok=False, error="boom"),
        ]
        m = compute_process_metrics(trace)
        assert m.tool_calls == 3
        assert m.tool_ok == 2
        assert m.tool_failed == 1
        assert m.success_rate == pytest.approx(2 / 3)
        assert m.failures[0]["tool"] == "maps_direction_walking"
        assert m.failures[0]["error"] == "boom"

    def test_elapsed_aggregation(self):
        trace = [_call("a", elapsed_ms=100), _call("b", elapsed_ms=300)]
        m = compute_process_metrics(trace)
        assert m.total_elapsed_ms == 400
        assert m.max_call_elapsed_ms == 300
        assert m.avg_call_elapsed_ms == pytest.approx(200.0)

    def test_search_and_detail_counts(self):
        trace = [
            _call("maps_around_search"),
            _call("maps_text_search"),
            _call("maps_search_detail"),
            _call("maps_search_detail"),
        ]
        m = compute_process_metrics(trace)
        assert m.search_calls == 2
        assert m.detail_calls == 2
        assert m.route_calls == 0

    def test_route_tool_detection_includes_bicycling(self):
        """官方 v4 骑行接口不叫 maps_direction_*，必须被识别为路径规划。"""
        m = compute_process_metrics([_call("maps_bicycling")])
        assert m.route_calls == 1
        assert m.has_route_call is True
        assert m.route_tool_used == "maps_bicycling"

    def test_mode_aligned_when_expected_tool_present(self):
        trace = [_call("maps_bicycling")]
        m = compute_process_metrics(trace, expected_mode="bicycling")
        assert m.mode_aligned is True

    def test_mode_misaligned_when_wrong_tool(self):
        """用户要骑行却调了步行接口 → 方式不对齐。"""
        trace = [_call("maps_direction_walking")]
        m = compute_process_metrics(trace, expected_mode="bicycling")
        assert m.mode_aligned is False

    def test_no_route_call_not_misaligned(self):
        """无结果场景没有路径调用是合理的，不该判为不对齐。"""
        m = compute_process_metrics([_call("maps_around_search")], expected_mode="walking")
        assert m.has_route_call is False
        assert m.mode_aligned is True

    def test_to_dict_roundtrip(self):
        m = compute_process_metrics([_call("maps_around_search")])
        d = m.to_dict()
        assert d["tool_calls"] == 1
        assert "success_rate" in d
        assert "mode_aligned" in d


class TestTokenUsage:
    def test_empty(self):
        u = TokenUsage.from_raw_calls([])
        assert u.total_tokens == 0
        assert u.calls == 0

    def test_openai_style(self):
        raw = [
            {
                "payload": {},
                "response": {
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "total_tokens": 150,
                    }
                },
            }
        ]
        u = TokenUsage.from_raw_calls(raw)
        assert u.prompt_tokens == 100
        assert u.completion_tokens == 50
        assert u.total_tokens == 150
        assert u.calls == 1

    def test_anthropic_style(self):
        raw = [{"payload": {}, "response": {"usage": {"input_tokens": 30, "output_tokens": 7}}}]
        u = TokenUsage.from_raw_calls(raw)
        assert u.prompt_tokens == 30
        assert u.completion_tokens == 7
        assert u.total_tokens == 37

    def test_total_only(self):
        raw = [{"payload": {}, "response": {"usage": {"total_tokens": 99}}}]
        u = TokenUsage.from_raw_calls(raw)
        assert u.total_tokens == 99

    def test_missing_usage_skipped(self):
        raw = [{"payload": {}, "response": {}}, {"payload": {}, "response": {"usage": {"total_tokens": 5}}}]
        u = TokenUsage.from_raw_calls(raw)
        assert u.calls == 1
        assert u.total_tokens == 5


class TestLatencyMetrics:
    """延迟分位数与并发加速比。"""

    def test_percentiles(self):
        trace = [_call("a", elapsed_ms=ms) for ms in range(1, 101)]
        m = compute_process_metrics(trace)
        assert m.p50_call_elapsed_ms == 50
        assert m.p95_call_elapsed_ms == 95
        assert m.p99_call_elapsed_ms == 99

    def test_single_call_percentiles(self):
        m = compute_process_metrics([_call("a", elapsed_ms=42)])
        assert m.p50_call_elapsed_ms == 42
        assert m.p95_call_elapsed_ms == 42
        assert m.p99_call_elapsed_ms == 42

    def test_empty_percentiles(self):
        m = compute_process_metrics([])
        assert m.p50_call_elapsed_ms == 0
        assert m.p95_call_elapsed_ms == 0

    def test_concurrency_speedup_serial(self):
        """串行时加速比应为 1.0。"""
        trace = [_call("a", elapsed_ms=1000), _call("b", elapsed_ms=1000)]
        m = compute_process_metrics(trace, wall_elapsed_ms=2000)
        assert m.concurrency_speedup == pytest.approx(1.0)

    def test_concurrency_speedup_parallel(self):
        """两次各 1000ms 的调用若在 500ms 内完成 → 加速比 4x。"""
        trace = [_call("a", elapsed_ms=1000), _call("b", elapsed_ms=1000)]
        m = compute_process_metrics(trace, wall_elapsed_ms=500)
        assert m.concurrency_speedup == pytest.approx(4.0)

    def test_no_wall_time_defaults_to_one(self):
        trace = [_call("a", elapsed_ms=1000)]
        m = compute_process_metrics(trace)
        assert m.concurrency_speedup == pytest.approx(1.0)

    def test_wall_elapsed_recorded(self):
        trace = [_call("a", elapsed_ms=100)]
        m = compute_process_metrics(trace, wall_elapsed_ms=37)
        assert m.wall_elapsed_ms == 37

    def test_to_dict_includes_latency_fields(self):
        m = compute_process_metrics([_call("a", elapsed_ms=100)], wall_elapsed_ms=50)
        d = m.to_dict()
        assert "p95_call_elapsed_ms" in d
        assert "wall_elapsed_ms" in d
        assert "concurrency_speedup" in d
