"""从 .env 文件加载环境变量（不覆盖已存在的环境变量）。

放在 ``cli.py`` 启动时调用，避免用户每次手动 export。
"""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path: str | Path | None = None) -> dict[str, str]:
    """读取 ``.env`` 并把未设置的环境变量补齐。

    Returns:
        本次实际设置的环境变量键值对。
    """
    env_path = Path(path) if path else Path(__file__).resolve().parent.parent.parent / ".env"
    if not env_path.is_file():
        return {}

    loaded: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        loaded[key] = value
        if key not in os.environ:
            os.environ[key] = value
    return loaded
