"""pytest 全局配置。

**安全约束**：测试必须完全脱离真实凭证运行。

- 删除所有高德 / LLM 相关的环境变量，避免测试意外发起真实网络请求，
  也避免密钥出现在任何失败输出或日志里。
- 单元测试一律使用 Mock 后端；真实数据的评测走 ``run.py eval``（需显式传 key）。
"""

from __future__ import annotations

import os

#: 测试期间必须清空的环境变量前缀。
_BLOCKED_PREFIXES = ("AMAP_", "LLM_", "JUDGE_", "OPENAI_", "DASHSCOPE_")


def pytest_configure(config: object) -> None:
    """测试会话开始前清空凭证类环境变量。"""
    for key in list(os.environ):
        if key.startswith(_BLOCKED_PREFIXES):
            os.environ.pop(key, None)
