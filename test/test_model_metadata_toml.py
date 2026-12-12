import sys
from pathlib import Path

import pytest

sys.path.insert(0, ".")

from backend.core.model.model_metadata import (
    ModelRouteError,
    _matches,
    initialize_model_metadata,
    resolve_metadata,
    resolve_route,
)
from backend.core.model import model_metadata as metadata_module


@pytest.fixture(autouse=True)
def clear_catalog():
    metadata_module._load_catalog.cache_clear()
    yield
    metadata_module._load_catalog.cache_clear()


def test_model_metadata_uses_repository_builtin_file(tmp_path: Path):
    builtin = Path("backend/core/model/model_metadata.toml")

    assert initialize_model_metadata() == builtin.resolve()
    assert not (tmp_path / "model_metadata.toml").exists()


def test_metadata_override_is_explicit_and_process_local(tmp_path: Path, monkeypatch):
    metadata_file = tmp_path / "model_metadata.toml"
    metadata_file.write_text(
        "\n".join([
            "[[rules]]",
            'name_patterns = ["^custom$"]',
            'protocol = "openai_responses"',
            'endpoint = "/custom/responses"',
            "context_length = 123456",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(metadata_module, "_BUILTIN_METADATA_FILE", metadata_file)
    metadata_module._load_catalog.cache_clear()
    meta = resolve_metadata(resolve_route("test", "custom"))
    assert meta["protocol"] == "openai_responses"
    assert meta["endpoint"] == "/custom/responses"
    assert meta["context_length"] == 123_456


def test_packaged_metadata_resolves_from_builtin_source():
    meta = resolve_metadata(resolve_route("test", "gpt-5.4-mini"))

    assert meta["context_length"] == 400_000


def test_openai_frontier_models_resolve_from_metadata_file():
    gpt_5_6 = resolve_metadata(resolve_route("test", "gpt-5.6-sol"))
    gpt_5_4_mini = resolve_metadata(resolve_route("test", "gpt-5.4-mini"))

    assert gpt_5_6["context_length"] == 1_050_000
    assert gpt_5_6["reasoning_effort"]["levels"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    assert gpt_5_4_mini["protocol"] == "openai_responses"
    assert gpt_5_4_mini["context_length"] == 400_000
    assert gpt_5_4_mini["supports_vision"] is True
    assert gpt_5_4_mini["reasoning_effort"]["levels"] == ["low", "medium", "high", "xhigh"]


@pytest.mark.parametrize(("model", "supports_none"), [
    ("gpt-6-astra", False),
    ("gpt-6.2-astra", False),
    ("openai/GPT-6.3-Astra", False),
    ("gpt-6.2-sol", False),
    ("openai/GPT-6.1-Sol", False),
    ("gpt-6-sol", True),
    ("gpt-6-luna", True),
    ("openai/GPT-6.1-Terra", True),
    ("gpt-6.1-terra-2026-11-01", True),
])
def test_gpt_6_models_resolve_current_capabilities(model, supports_none):
    meta = resolve_metadata(resolve_route("gateway", model))
    levels = ["low", "medium", "high", "xhigh", "max"]
    if supports_none:
        levels.insert(0, "none")

    assert meta["protocol"] == "openai_responses"
    assert meta["endpoint"] == "/responses"
    assert meta["context_length"] == 1_050_000
    assert meta["max_output_tokens"] == 128_000
    assert meta["supports_vision"] is True
    assert meta["reasoning_effort"] == {"levels": levels, "default": "medium"}
    assert meta["reasoning_profile"]["carrier"] == "responses_items"


def test_model_metadata_rule_matching_is_case_insensitive():
    assert _matches("gpt-5.4-mini", ["^GPT-5\\.4-MINI$"])
    assert not _matches("anything", [])


def test_siliconflow_namespaced_models_resolve_from_short_model_name():
    deepseek = resolve_metadata(resolve_route("test", "deepseek-ai/DeepSeek-V3"))
    assert deepseek["supports_vision"] is False
    assert deepseek["thinking"] == {"toggleable": True, "default_enabled": True}

    qwen_coder = resolve_metadata(resolve_route("test", "Qwen/Qwen3-Coder-480B-A35B-Instruct"))
    assert qwen_coder["supports_vision"] is False
    assert qwen_coder["thinking"] == {"toggleable": True, "default_enabled": True}

    glm = resolve_metadata(resolve_route("test", "THUDM/GLM-4.5-Air"))
    assert glm["supports_vision"] is False
    assert glm["thinking"] == {"toggleable": True, "default_enabled": True}


@pytest.mark.parametrize(("model", "toggleable", "default_effort", "default_thinking"), [
    ("claude-opus-4-8", True, None, False),
    ("claude-fable-5-1", False, "high", True),
    ("claude-fable-5-2", False, "high", True),
    ("anthropic/claude-mythos-5-2", False, "high", True),
    ("anthropic/claude-mythos-5-1", False, "high", True),
    ("claude-opus-5-5", False, "medium", True),
    ("claude-sonnet-5-5", False, "high", True),
    ("claude-haiku-5-5", True, "medium", True),
    ("claude-opus-5", True, "high", True),
    ("claude-sonnet-5", True, "high", True),
])
def test_claude_models_resolve_from_metadata_file(model, toggleable, default_effort, default_thinking):
    meta = resolve_metadata(resolve_route("test", model))
    assert meta["protocol"] == "anthropic_messages"
    assert meta["context_length"] == 1_000_000
    assert meta["max_output_tokens"] == 128_000
    assert meta["supports_vision"] is True
    assert meta["reasoning_effort"]["levels"] == ["low", "medium", "high", "xhigh", "max"]
    assert meta["reasoning_effort"].get("default") == default_effort
    assert meta["thinking"] == {"toggleable": toggleable, "default_enabled": default_thinking}


def test_output_budget_is_not_part_of_continuation_identity():
    entry = {"protocol": "anthropic_messages", "context_length": 200_000}
    original = metadata_module._route_from_entry("gateway", "custom", entry, {})
    configured = metadata_module._route_from_entry(
        "gateway", "custom", {**entry, "max_output_tokens": 64_000}, {},
    )
    assert configured["route_id"] == original["route_id"]
    assert resolve_metadata(original)["max_output_tokens"] is None
    assert resolve_metadata(configured)["max_output_tokens"] == 64_000


def test_qwen_deepseek_glm_and_gemini_models_resolve_from_metadata_file():
    qwen = resolve_metadata(resolve_route("test", "qwen3-coder-plus"))
    assert qwen["context_length"] == 1_000_000
    assert qwen["supports_vision"] is False
    assert qwen["thinking"] == {"toggleable": True, "default_enabled": True}

    qwen_vl = resolve_metadata(resolve_route("test", "qwen3-vl-plus"))
    assert qwen_vl["context_length"] == 262_144
    assert qwen_vl["supports_vision"] is True

    deepseek = resolve_metadata(resolve_route("test", "deepseek-v4-pro"))
    assert deepseek["context_length"] == 1_000_000
    assert deepseek["reasoning_effort"]["levels"] == ["low", "high", "max"]
    assert deepseek["reasoning_effort"]["default"] == "high"
    assert deepseek["thinking"] == {"toggleable": True, "default_enabled": True}

    glm = resolve_metadata(resolve_route("test", "glm-5.2"))
    assert glm["context_length"] == 1_000_000
    assert glm["supports_vision"] is False
    assert glm["thinking"] == {"toggleable": True, "default_enabled": True}

    gemini = resolve_metadata(resolve_route("test", "gemini-2.5-flash"))
    assert gemini["context_length"] == 1_048_576
    assert gemini["supports_vision"] is True
    assert gemini["reasoning_effort"]["levels"] == ["dynamic", "low", "medium", "high"]
    assert gemini["thinking"] == {"toggleable": True, "default_enabled": False}


@pytest.mark.parametrize(("model", "levels", "default"), [
    ("gemini-4-argon", ["low", "medium", "high"], "medium"),
    ("models/gemini-4-carbon", ["low", "medium", "high"], "medium"),
    ("models/gemini-4-neon", ["low", "medium", "high", "xhigh"], "high"),
    ("gemini-4-hydrogen", ["low", "medium", "high", "xhigh"], "high"),
    ("models/gemini-3.8-flash", ["low", "medium", "high"], "medium"),
    ("gemini-3.6-flash", ["minimal", "low", "medium", "high"], "medium"),
    ("gemini-3.5-flash-lite", ["minimal", "low", "medium", "high"], "minimal"),
    ("gemini-3.1-flash-lite-preview", ["minimal", "low", "medium", "high"], "minimal"),
    ("gemini-3.1-pro-preview-customtools", ["low", "medium", "high"], "high"),
    ("gemini-3-flash-preview", ["minimal", "low", "medium", "high"], "high"),
    ("gemini-3-pro-preview", ["low", "high"], "high"),
])
def test_gemini_models_resolve_current_capabilities(model, levels, default):
    meta = resolve_metadata(resolve_route("gateway", model))

    assert meta["protocol"] == "gemini_generate_content"
    assert meta["context_length"] == 1_048_576
    assert meta["supports_vision"] is True
    assert meta["reasoning_effort"] == {"levels": levels, "default": default}
    assert meta["thinking"] == {"toggleable": False, "default_enabled": True}
    assert meta["reasoning_profile"]["carrier"] == "gemini_signature"
    assert meta["reasoning_profile"]["controls"] == {"effort_field": "thinkingLevel"}
    if "gemini-4-" in model:
        assert meta["max_output_tokens"] == 65_536


def test_aggregate_reasoning_aliases_preserve_chat_reasoning():
    for model in ("k3", "qwen-reasoner", "qwen3.5-thinking", "qwen3.6-reasoner"):
        meta = resolve_metadata(resolve_route("gateway", model))

        assert meta["reasoning_profile"]["carrier"] == "chat_reasoning_content"
        assert meta["reasoning_profile"]["history_policy"] == "all_assistant_messages"
        assert meta["reasoning_profile"]["strict"] is True


@pytest.mark.parametrize(("model", "vision"), [
    ("deepseek-flash", True),
    ("deepseek-ai/DeepSeek-V4.1-Flash", True),
    ("deepseek-v4-flash", True),
    ("deepseek-v4-flash-vision-exp", True),
    ("deepseek-v4-pro", False),
])
def test_deepseek_models_resolve_current_capabilities(model, vision):
    meta = resolve_metadata(resolve_route("ustc", model))
    assert meta["protocol"] == "openai_chat_completions"
    assert meta["context_length"] == 1_000_000
    assert meta["supports_vision"] is vision
    assert meta["max_output_tokens"] == 393_216
    assert meta["reasoning_effort"] == {"levels": ["low", "high", "max"], "default": "high"}
    assert meta["thinking"] == {"toggleable": True, "default_enabled": True}
    assert meta["reasoning_profile"]["history_policy"] == "all_assistant_messages"


@pytest.mark.parametrize(("model", "context", "output", "vision", "levels", "default", "toggleable", "history"), [
    ("kimi-k3", 1_048_576, 1_048_576, True, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("moonshotai/Kimi-K3.1-Pro-Highspeed", 1_048_576, 1_048_576, True, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("kimi-k2.7-code", 262_144, None, True, None, None, False, "all_assistant_messages"),
    ("zai/GLM-5.3[1m]", 1_000_000, 131_072, False, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("glm-5.3-flash", 1_000_000, 131_072, True, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("GLM-5.3-FlashX", 1_000_000, 131_072, True, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("zai/GLM-5.4[1m]", 1_000_000, 131_072, True, ["low", "high", "max"], "max", False, "all_assistant_messages"),
    ("qwen4-max", 1_000_000, 262_144, True, ["low", "high", "xhigh"], "high", True, "all_assistant_messages"),
    ("qwen4-max-preview", 1_000_000, 262_144, True, ["low", "high", "xhigh"], "high", True, "all_assistant_messages"),
    ("qwen4-max-preview-1101", 1_000_000, 393_216, True, None, None, True, "drop"),
    ("Qwen/Qwen4-35B-A3B", 1_000_000, 262_144, True, ["low", "high", "xhigh"], "high", True, "drop"),
    ("qwen3.8-max", 1_000_000, 131_072, True, ["low", "medium", "xhigh"], "xhigh", True, "all_assistant_messages"),
    ("qwen3.8-flash", 1_000_000, 131_072, True, ["low", "medium", "xhigh"], "xhigh", True, "all_assistant_messages"),
    ("mimo-v2.6-pro-ultraspeed", 1_000_000, 131_072, True, None, None, True, "all_assistant_messages"),
    ("XiaomiMiMo/MiMo-V2.6-Flash", 1_000_000, 131_072, True, None, None, True, "all_assistant_messages"),
    ("mimo-v2-flash", 262_144, None, False, None, None, True, "tool_assistant_messages"),
    ("deepseek-v4-flash-0424", 1_000_000, None, False, ["high", "max"], "high", True, "tool_assistant_messages"),
])
def test_chat_model_capabilities_keep_version_boundaries(
    model, context, output, vision, levels, default, toggleable, history,
):
    meta = resolve_metadata(resolve_route("gateway", model))
    assert meta["protocol"] == "openai_chat_completions"
    assert meta["context_length"] == context
    assert meta["max_output_tokens"] == output
    assert meta["supports_vision"] is vision
    assert meta["supports_tools"] is True
    assert meta["reasoning_effort"] == ({"levels": levels, "default": default} if levels else None)
    assert meta["thinking"] == {"toggleable": toggleable, "default_enabled": True}
    assert meta["reasoning_profile"]["history_policy"] == history
    assert metadata_module.normalize_thinking(False, meta) is (False if toggleable else None)


def test_unknown_model_falls_back_to_plain_chat_completions():
    route = resolve_route("gateway", "unlisted-model")
    meta = resolve_metadata(route)

    assert route["protocol"] == "openai_chat_completions"
    assert route["endpoint"] == "/chat/completions"
    assert meta["reasoning_profile"]["carrier"] == "none"
    assert meta["reasoning_effort"] is None
    assert meta["thinking"] is None


def test_legacy_metadata_without_protocol_uses_plain_chat_fallback(
    tmp_path: Path,
    monkeypatch,
):
    metadata_file = tmp_path / "model_metadata.toml"
    metadata_file.write_text(
        "\n".join([
            "[[rules]]",
            'name_patterns = ["^legacy-model$"]',
            'api_formats = ["responses"]',
            "context_length = 123456",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(metadata_module, "_BUILTIN_METADATA_FILE", metadata_file)
    metadata_module._load_catalog.cache_clear()

    meta = resolve_metadata(resolve_route("gateway", "legacy-model"))

    assert meta["protocol"] == "openai_chat_completions"
    assert meta["context_length"] is None
    assert meta["reasoning_profile"]["carrier"] == "none"


def test_invalid_metadata_protocol_fails_before_network_request(tmp_path: Path, monkeypatch):
    metadata_file = tmp_path / "model_metadata.toml"
    metadata_file.write_text(
        "\n".join([
            "[[rules]]",
            'name_patterns = ["^broken$"]',
            'protocol = "unknown"',
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(metadata_module, "_BUILTIN_METADATA_FILE", metadata_file)
    metadata_module._load_catalog.cache_clear()

    with pytest.raises(ModelRouteError, match="协议无效"):
        resolve_route("gateway", "broken")
