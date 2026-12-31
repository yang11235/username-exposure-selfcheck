"""AI 配置解析（maigret.ai）与 Web 端共用规则的测试。"""

from maigret import ai
from maigret.web import ai_summary


def test_web_defaults_come_from_shared_constants():
    assert ai_summary.DEFAULTS["model"] == ai.DEFAULT_AI_MODEL
    assert ai_summary.DEFAULTS["base_url"] == ai.DEFAULT_AI_BASE_URL
    assert ai.DEFAULT_AI_MODEL == "gpt-5.4"


def test_empty_base_url_falls_back_to_default():
    cfg = ai.resolve_ai_config(
        {"openai_api_key": "sk-x", "openai_model": "gpt-5.4", "openai_api_base_url": ""},
        env={},
    )

    assert cfg["base_url"] == ai.DEFAULT_AI_BASE_URL
    assert cfg["model"] == ai.DEFAULT_AI_MODEL


def test_deepseek_env_switches_model_when_only_default_model_present():
    """Settings 会把 openai_model 填成默认值，不能因此让 DeepSeek 用 gpt-5.4。"""
    cfg = ai.resolve_ai_config(
        {"openai_api_key": "", "openai_model": ai.DEFAULT_AI_MODEL, "openai_api_base_url": ""},
        env={"DEEPSEEK_API_KEY": "sk-ds"},
    )

    assert cfg["base_url"] == ai.DEEPSEEK_AI_BASE_URL
    assert cfg["model"] == ai.DEEPSEEK_AI_MODEL


def test_deepseek_env_keeps_explicit_model_and_base_url():
    cfg = ai.resolve_ai_config(
        {
            "openai_api_key": "",
            "openai_model": "chain:auto",
            "openai_api_base_url": "http://127.0.0.1:18900/v1",
        },
        env={"DEEPSEEK_API_KEY": "sk-ds"},
    )

    assert cfg["model"] == "chain:auto"
    assert cfg["base_url"] == "http://127.0.0.1:18900/v1"


def test_settings_key_wins_over_env():
    cfg = ai.resolve_ai_config(
        {"openai_api_key": "sk-settings"},
        env={"OPENAI_API_KEY": "sk-env"},
    )

    assert cfg["api_key"] == "sk-settings"
    assert cfg["source"] == "settings.json"


def test_resolve_api_key_accepts_deepseek_env(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")

    class Empty:
        openai_api_key = ""

    assert ai.resolve_api_key(Empty()) == "sk-ds"
