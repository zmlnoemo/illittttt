"""并发优化的实测对比：串行 vs 并发（真实高德 API）。

输出写入 artifacts/perf_compare.txt，避免终端管道缓冲。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

from gaode_skill.agent import ReferenceExecutor  # noqa: E402
from gaode_skill.amap_client import AmapClient  # noqa: E402
from gaode_skill.metrics import compute_process_metrics  # noqa: E402

REQUEST = "我在杭州武林广场（120.161800,30.274500），找咖啡馆，步行 15 分钟内，推荐 3 家"

lines: list[str] = []


def run(label: str, max_concurrency: int, qps: float):
    client = AmapClient(max_concurrency=max_concurrency, qps=qps)
    started = time.monotonic()
    result = ReferenceExecutor(client).run(REQUEST)
    elapsed = time.monotonic() - started

    metrics = compute_process_metrics(
        client.trace(), expected_mode="walking", wall_elapsed_ms=int(elapsed * 1000)
    )
    lines.append(f"\n{'=' * 68}")
    lines.append(f"[{label}] max_concurrency={max_concurrency} qps={qps}")
    lines.append("=" * 68)
    lines.append(f"  端到端耗时(墙钟) : {elapsed:.2f} 秒")
    lines.append(f"  工具调用次数     : {metrics.tool_calls}")
    lines.append(f"  成功率           : {metrics.success_rate:.2%}")
    lines.append(f"  失败次数         : {metrics.tool_failed}")
    lines.append(f"  候选数           : {len(result.candidates)}")
    lines.append(f"  状态             : {result.status}")
    lines.append(f"  单次调用 p50/p95 : {metrics.p50_call_elapsed_ms}/{metrics.p95_call_elapsed_ms} ms")
    lines.append(f"  并发加速比       : {metrics.concurrency_speedup:.2f}x")
    if metrics.failures:
        for f in metrics.failures[:3]:
            lines.append(f"    FAIL {f['tool']}: {f['error'][:120]}")
    return elapsed, result, client


serial_elapsed, serial_result, serial_client = run("串行", 1, 2.5)
concurrent_elapsed, concurrent_result, concurrent_client = run("并发", 6, 2.5)

lines.append(f"\n{'=' * 68}\n对比\n{'=' * 68}")
lines.append(f"  串行耗时  : {serial_elapsed:.2f} 秒")
lines.append(f"  并发耗时  : {concurrent_elapsed:.2f} 秒")
lines.append(f"  加速比    : {serial_elapsed / concurrent_elapsed:.2f}x")
lines.append(f"  节省      : {serial_elapsed - concurrent_elapsed:.2f} 秒")
lines.append(f"  结果一致  : {serial_result.answer == concurrent_result.answer}")
lines.append(
    f"  候选一致  : "
    f"{[c['poi_id'] for c in serial_result.candidates] == [c['poi_id'] for c in concurrent_result.candidates]}"
)

(ROOT / "artifacts" / "perf_compare.txt").write_text("\n".join(lines), encoding="utf-8")
print("已写入 artifacts/perf_compare.txt")
