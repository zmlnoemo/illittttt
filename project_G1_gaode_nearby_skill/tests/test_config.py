"""环境变量加载与 CLI 参数的单元测试。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gaode_skill.dotenv import load_dotenv  # noqa: E402


def test_load_dotenv_sets_missing_vars(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "AMAP_MAPS_API_KEY=test-key\n"
        'LLM_MODEL="qwen-max"\n'
        "EMPTY_VALUE=\n"
        "\n"
        "INVALID_LINE_NO_EQUALS\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("AMAP_MAPS_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)

    loaded = load_dotenv(env_file)

    assert loaded["AMAP_MAPS_API_KEY"] == "test-key"
    assert loaded["LLM_MODEL"] == "qwen-max"
    assert os.environ["AMAP_MAPS_API_KEY"] == "test-key"
    assert os.environ["LLM_MODEL"] == "qwen-max"


def test_load_dotenv_does_not_override_existing(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("AMAP_MAPS_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("AMAP_MAPS_API_KEY", "from-shell")

    load_dotenv(env_file)

    assert os.environ["AMAP_MAPS_API_KEY"] == "from-shell"


def test_load_dotenv_missing_file_is_noop(tmp_path):
    assert load_dotenv(tmp_path / "nonexistent.env") == {}


def test_env_example_is_present_and_has_placeholders():
    """仓库应提供 .env.example 且不含真实密钥。"""
    example = PROJECT_ROOT / ".env.example"
    assert example.is_file()
    content = example.read_text(encoding="utf-8")
    assert "AMAP_MAPS_API_KEY=" in content
    assert "LLM_API_KEY=" in content
    # 示例中不应出现任何像真实密钥的长串
    for line in content.splitlines():
        if line.strip().startswith(("AMAP_MAPS_API_KEY=", "LLM_API_KEY=")):
            assert line.split("=", 1)[1].strip() == ""


def test_skill_md_contains_no_secret():
    """提交物中不得包含密钥。"""
    skill = PROJECT_ROOT / "skill" / "gaode" / "SKILL.md"
    content = skill.read_text(encoding="utf-8")
    assert "API_KEY" not in content
    assert "apiKey" not in content
