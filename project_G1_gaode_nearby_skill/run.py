"""项目入口脚本：无需安装包，直接 ``python run.py <子命令>``。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from gaode_skill.cli import main as cli_main  # noqa: E402


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""

    if command == "eval-mock":
        from gaode_skill.eval_mock import main as mock_main

        raise SystemExit(mock_main())

    if command == "eval-baseline":
        from gaode_skill.eval_baseline import main as baseline_main

        raise SystemExit(baseline_main())

    raise SystemExit(cli_main(sys.argv[1:]))
