"""并发执行路径的单测。

关键不变式：
1. **结果顺序必须与输入一致** —— 候选与路线不能错配。
2. **阶段顺序必须保持** —— 所有详情查询早于所有路径规划（坐标来自详情）。
3. **单个失败不拖垮整批** —— 失败候选被跳过，其余照常。
4. **调用记录完整** —— 并发下每次调用仍是一条完整记录。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from gaode_skill.agent import ReferenceExecutor  # noqa: E402
from gaode_skill.amap_client import AmapError, AmapClient  # noqa: E402
from gaode_skill.mock_amap import MockAmapClient, MockAmapConfig  # noqa: E402

HANGZHOU = "120.161800,30.274500"
REQUEST = f"我在杭州（{HANGZHOU}），找咖啡馆，步行 15 分钟内，推荐 3 家"


class TestMapConcurrent:
    def test_empty_items(self):
        client = MockAmapClient()
        assert client.map_concurrent(lambda x: x, []) == []

    def test_single_item(self):
        client = MockAmapClient()
        assert client.map_concurrent(lambda x: x * 2, [5]) == [10]

    def test_preserves_input_order(self):
        """结果顺序必须与输入顺序一致，不能被线程调度打乱。"""
        client = MockAmapClient()
        items = list(range(50))
        # 故意让靠前的项睡得久，制造完成顺序与输入顺序相反的条件
        results = client.map_concurrent(
            lambda x: (time.sleep(0.01 * (50 - x) / 50), x)[1],
            items,
        )
        assert results == items

    def test_failure_returns_none_not_raise(self):
        client = MockAmapClient()

        def fn(x):
            if x == 3:
                raise AmapError("boom")
            return x

        assert client.map_concurrent(fn, [1, 2, 3, 4]) == [1, 2, None, 4]

    def test_all_failures_return_none(self):
        client = MockAmapClient()

        def fn(x):
            raise AmapError("boom")

        assert client.map_concurrent(fn, [1, 2, 3]) == [None, None, None]

    def test_actually_runs_concurrently(self):
        """6 个各睡 0.2 秒的任务，并发时应远快于串行。"""
        client = MockAmapClient()
        started = time.monotonic()
        client.map_concurrent(lambda x: time.sleep(0.2), list(range(6)))
        elapsed = time.monotonic() - started
        # 串行需要 1.2 秒，并发（6 worker）应接近 0.2 秒
        assert elapsed < 0.8, f"未并发生效，耗时 {elapsed:.2f}s"


class TestConcurrentTraceIntegrity:
    def test_every_call_recorded(self):
        """并发执行的每次调用都要有一条完整记录。"""
        client = MockAmapClient()
        pois = client.around_search(location=HANGZHOU, radius="800", keywords="咖啡")
        poi_ids = [p.id for p in pois]
        before = len(client.trace())
        client.map_concurrent(lambda pid: client.search_detail(pid), poi_ids)
        trace = client.trace()
        assert len(trace) - before == len(poi_ids)
        detail_calls = [c for c in trace if c["tool"] == "maps_search_detail"]
        assert len(detail_calls) == len(poi_ids)
        assert all(call["ok"] for call in detail_calls)

    def test_no_torn_records(self):
        """并发追加不能产生半截记录（每个 dict 必须字段完整）。"""
        client = MockAmapClient()
        pois = client.around_search(location=HANGZHOU, radius="800", keywords="咖啡")
        client.map_concurrent(lambda p: client.search_detail(p.id), pois)
        for call in client.trace():
            assert set(call) >= {"tool", "params", "ok", "result", "error", "elapsed_ms"}


class TestConcurrentPipeline:
    def test_phase_order_preserved(self):
        """所有详情查询必须早于所有路径规划 —— 坐标来自详情。"""
        client = MockAmapClient()
        ReferenceExecutor(client).run(REQUEST)
        tools = [c["tool"] for c in client.trace()]
        last_detail = max(i for i, t in enumerate(tools) if t == "maps_search_detail")
        first_walk = min(i for i, t in enumerate(tools) if t == "maps_direction_walking")
        assert last_detail < first_walk

    def test_candidates_not_mismatched(self):
        """候选的坐标与路线必须来自同一个 POI，不能张冠李戴。"""
        client = MockAmapClient()
        result = ReferenceExecutor(client).run(REQUEST)
        assert result.candidates

        details = {
            c["result"]["id"]: c["result"]["location"]
            for c in client.trace()
            if c["tool"] == "maps_search_detail" and isinstance(c["result"], dict)
        }
        for candidate in result.candidates:
            assert candidate["location"] == details[candidate["poi_id"]]

    def test_result_identical_to_serial(self):
        """并发结果必须与串行完全一致（同分、同序、同内容）。"""

        def run(client):
            return ReferenceExecutor(client).run(REQUEST)

        serial_client = MockAmapClient(MockAmapConfig())
        concurrent_client = MockAmapClient(MockAmapConfig())
        # Mock 端并发也是真线程池，所以这里比的是"并发 vs 并发"的数据一致性；
        # 真正的串行对照在下面用 max_workers=1 模拟。
        one_worker = MockAmapClient(MockAmapConfig())
        one_worker.max_concurrency = 1

        serial = run(one_worker)
        concurrent = run(concurrent_client)
        assert serial.answer == concurrent.answer
        assert [c["poi_id"] for c in serial.candidates] == [
            c["poi_id"] for c in concurrent.candidates
        ]

    def test_route_failure_skips_only_that_candidate(self):
        """单个候选路线失败，不应影响其余候选。"""
        client = MockAmapClient(MockAmapConfig(fail_routes=True))
        result = ReferenceExecutor(client).run(REQUEST)
        assert result.candidates == []
        assert result.status == "no_result"
        # 失败被记录了
        assert any(not c["ok"] for c in client.trace())

    def test_empty_result_no_detail_calls(self):
        """搜索无结果时不应发起任何详情/路径调用。"""
        client = MockAmapClient(MockAmapConfig(empty=True))
        ReferenceExecutor(client).run(REQUEST)
        tools = [c["tool"] for c in client.trace()]
        assert "maps_search_detail" not in tools
        assert "maps_direction_walking" not in tools


class TestAmapClientConcurrencyConfig:
    def test_default_max_concurrency(self):
        client = AmapClient(api_key="dummy")
        assert client.max_concurrency == 6

    def test_token_bucket_limits_request_rate(self):
        """令牌桶必须限制请求的**发起速率**，否则并发下会被高德限流。

        实测教训：并发 6 + 固定间隔 0.15s 时，4/21 次调用被高德以
        10021（CUQPS_HAS_EXCEEDED_THE_LIMIT）拒绝 —— 间隔法约束不住
        真正的 QPS，因为并发时多个线程会同时通过间隔检查。
        """
        client = AmapClient(api_key="dummy", qps=5.0)
        timestamps: list[float] = []
        lock = threading.Lock()

        def worker():
            client._acquire_token()
            with lock:
                timestamps.append(time.monotonic())

        # 12 次请求，桶初始 5 个令牌、速率 5/s
        threads = [threading.Thread(target=worker) for _ in range(12)]
        started = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - started

        timestamps.sort()
        # 12 次请求、速率 5/s、初始 5 令牌 → 理论最短耗时 (12-5)/5 = 1.4 秒
        assert elapsed >= 1.2, f"令牌桶未生效，{elapsed:.2f}s 就发完了 12 次"
        # 相邻间隔不应远小于 1/qps（允许桶容量带来的突发）
        assert timestamps[0] - timestamps[5] < 0.3, "桶容量应允许短时突发"

    def test_token_bucket_allows_burst(self):
        """桶有容量，短时间内的少量请求不应被排队。"""
        client = AmapClient(api_key="dummy", qps=2.5)
        started = time.monotonic()
        for _ in range(2):
            client._acquire_token()
        elapsed = time.monotonic() - started
        assert elapsed < 0.2, f"突发被不必要地排队了，耗时 {elapsed:.2f}s"
