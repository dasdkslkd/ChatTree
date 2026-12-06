import json
from pathlib import Path

import pytest

from backend.core import home


def test_resolve_chattree_home_prefers_explicit_env(monkeypatch, tmp_path):
    configured = tmp_path / "configured-home"
    monkeypatch.setenv("CHATTREE_HOME", str(configured))

    assert home.resolve_chattree_home() == configured


def test_resolve_chattree_home_uses_userprofile_on_windows(monkeypatch, tmp_path):
    user = tmp_path / "User"
    monkeypatch.delenv("CHATTREE_HOME", raising=False)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setattr(home, "_is_windows", lambda: True)

    assert home.resolve_chattree_home() == user / ".chattree"


def test_resolve_chattree_home_uses_home_elsewhere(monkeypatch, tmp_path):
    user = tmp_path / "home"
    monkeypatch.delenv("CHATTREE_HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setattr(home, "_is_windows", lambda: False)

    assert home.resolve_chattree_home() == user / ".chattree"


def test_main_wires_legacy_chat_files_and_canonical_tool_results():
    main_source = Path("main.py").read_text(encoding="utf-8")

    assert 'ChatStorage(str(persistence.home / "conversations"))' in main_source
    assert 'PromptStorage(str(persistence.home / "prompts"))' in main_source
    assert "ToolResultStorage" not in main_source
    assert "ToolManager(runtime_config, chat_repository=chat_repository)" in main_source
    assert "tool_manager.register(MemoryTool(memory_store))" in main_source
    assert "app.state.memory_store = memory_store" in main_source
    assert "RunManager.recover_incomplete_runs(" in main_source


def test_default_config_uses_chattree_home(monkeypatch, tmp_path):
    from backend.core.config.config import Config

    configured_home = tmp_path / "home"
    monkeypatch.setenv("CHATTREE_HOME", str(configured_home))

    config = Config()

    assert Path(config.config_path) == configured_home / "config.json"


@pytest.mark.parametrize("legacy_settings", [
    {"conversation_title_provider": "my-previous-title-provider"},
    {"conversation_title_model": {"provider_id": "my-previous-title-provider", "model_id": "glm-4.7-flash"}},
])
def test_existing_title_selection_keeps_automatic_generation_enabled(tmp_path, legacy_settings):
    from backend.core.config.config import Config

    path = tmp_path / "config.json"
    original = Config(str(path), load_from_disk=False)
    original.data.pop("conversation_title_model")
    original.data.update(legacy_settings)
    original.save()

    loaded = Config(str(path))
    expected = {"enabled": True, "provider_id": "my-previous-title-provider", "model_id": "glm-4.7-flash"}
    assert loaded.data["conversation_title_model"] == expected
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["conversation_title_model"] == expected
    assert "conversation_title_provider" not in saved


def test_existing_config_requires_complete_model_transport(tmp_path):
    from backend.core.config.config import Config

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({
            "provider": {},
            "default_provider": "",
            "default_model": "",
            "model_transport": {"request_deadline_seconds": 1},
        }),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="字段不完整"):
        Config(str(config_path))
