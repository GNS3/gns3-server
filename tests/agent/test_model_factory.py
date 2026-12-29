"""
Tests for the model factory request controls.

A silent provider connection used to wait for the OpenAI SDK default of
600s before the SDK retried. The factory now sets a shorter timeout and
a bounded retry count for the providers that accept them, gives title
generation its own short budget, keeps usage metadata in streaming mode,
and never sends sampling parameters.
"""

from typing import Any

import pytest

from gns3server.agent.gns3_copilot.agent import model_factory


def _config(**overrides: Any) -> dict[str, Any]:
    config = {
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "api_key": "test-key",
        "base_url": "https://api.deepseek.com/v1",
    }
    config.update(overrides)
    return config


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Capture the kwargs passed to init_chat_model."""
    box: dict[str, Any] = {}

    def fake_init_chat_model(**kwargs: Any) -> object:
        box.update(kwargs)
        return object()

    monkeypatch.setattr(model_factory, "init_chat_model", fake_init_chat_model)
    return box


def test_base_model_gets_timeout_and_bounded_retries(captured: dict[str, Any]) -> None:
    model_factory.create_base_model(_config())

    assert captured["timeout"] == model_factory.DEFAULT_REQUEST_TIMEOUT_S
    assert captured["max_retries"] == model_factory.DEFAULT_MAX_RETRIES
    assert captured["stream_usage"] is True
    # DeepSeek thinking stays disabled
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}


def test_request_timeout_from_config_wins(captured: dict[str, Any]) -> None:
    model_factory.create_base_model(_config(request_timeout="60"))
    assert captured["timeout"] == 60.0


@pytest.mark.parametrize("value", ["abc", 0, -5, None])
def test_invalid_request_timeout_falls_back(captured: dict[str, Any], value: Any) -> None:
    model_factory.create_base_model(_config(request_timeout=value))
    assert captured["timeout"] == model_factory.DEFAULT_REQUEST_TIMEOUT_S


def test_providers_without_request_controls_get_none(captured: dict[str, Any]) -> None:
    """Ollama rejects these kwargs at construction."""
    model_factory.create_base_model(_config(provider="ollama", base_url="http://localhost:11434"))

    assert "timeout" not in captured
    assert "max_retries" not in captured
    assert "stream_usage" not in captured


def test_google_genai_gets_timeout_but_not_stream_usage(captured: dict[str, Any]) -> None:
    """google_genai accepts timeout/max_retries (its SDK sets no read
    timeout by default, so a wedged connection would hang the turn
    forever) but not the OpenAI-style stream_usage flag."""
    model_factory.create_base_model(
        _config(provider="google_genai", base_url="https://generativelanguage.googleapis.com")
    )

    assert captured["timeout"] == model_factory.DEFAULT_REQUEST_TIMEOUT_S
    assert captured["max_retries"] == model_factory.DEFAULT_MAX_RETRIES
    assert "stream_usage" not in captured


def test_title_model_gets_a_short_request_budget(captured: dict[str, Any]) -> None:
    model_factory.create_title_model(_config())

    assert captured["timeout"] == model_factory.TITLE_REQUEST_TIMEOUT_S
    assert captured["max_retries"] == model_factory.TITLE_MAX_RETRIES
    assert captured["stream_usage"] is True


def test_title_model_honors_a_stricter_configured_timeout(captured: dict[str, Any]) -> None:
    model_factory.create_title_model(_config(request_timeout="10"))
    assert captured["timeout"] == 10.0


def test_title_model_ignores_a_looser_configured_timeout(captured: dict[str, Any]) -> None:
    model_factory.create_title_model(_config(request_timeout="600"))
    assert captured["timeout"] == model_factory.TITLE_REQUEST_TIMEOUT_S


def test_title_model_providers_without_request_controls_get_none(captured: dict[str, Any]) -> None:
    """Ollama rejects these kwargs at construction; the title budget must
    not leak into providers that cannot accept it."""
    model_factory.create_title_model(_config(provider="ollama", base_url="http://localhost:11434"))

    assert "timeout" not in captured
    assert "max_retries" not in captured
    assert "stream_usage" not in captured


def test_temperature_is_never_forwarded(captured: dict[str, Any]) -> None:
    """Sampling parameters are gone entirely: the Anthropic API rejects
    them on every model and the OpenAI reasoning models reject temperature,
    so every provider runs at its default temperature — even when a legacy
    stored config still carries a value."""
    model_factory.create_base_model(_config(temperature=0.3))
    model_factory.create_title_model(_config(temperature=0.3))

    assert "temperature" not in captured
