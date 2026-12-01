import asyncio

import pytest
from pydantic import ValidationError
from pathlib import Path
from types import SimpleNamespace

from backend.api.routes import config as config_route
from backend.core.config.config import Config
from backend.core.tools.orchestrator import ToolOrchestrator
from backend.core.tools.security.approval import ApprovalManager
from backend.core.tools.security.logical_sandbox import LogicalSandbox
from backend.core.tools.security.permissions import PermissionEngine


class FakeToolManager:
    instances = []

    def __init__(self, config):
        self.config = config
        self.closed = False
        self.initialized = False
        FakeToolManager.instances.append(self)

    async def init(self):
        self.initialized = True

    async def close(self):
        self.closed = True


class FakeModelManager:
    pass


def test_update_config_refreshes_tool_orchestrator_runtime_references(tmp_path, monkeypatch):
    async def run():
        FakeToolManager.instances = []
        monkeypatch.setattr(config_route, "ToolManager", FakeToolManager)
        monkeypatch.setattr(config_route, "ModelManager", FakeModelManager)

        config_path = tmp_path / "config.json"
        old_workspace = tmp_path / "old-workspace"
        new_workspace = tmp_path / "new-workspace"
        old_workspace.mkdir()
        new_workspace.mkdir()

        config_manager = Config(str(config_path))
        config_manager.data = {
            **config_manager.data,
            "provider": {},
            "default_provider": "",
            "tools": {
                "permissions": {
                    "sandbox": {
                        "workspace_roots": [str(old_workspace)],
                        "protected_paths": [".git"],
                    }
                }
            },
        }
        config_manager.save()

        old_tool_manager = FakeToolManager(config_manager.data)
        approval_manager = ApprovalManager()
        orchestrator = ToolOrchestrator(
            tool_manager=old_tool_manager,
            permission_engine=PermissionEngine.default(),
            approval_manager=approval_manager,
            logical_sandbox=LogicalSandbox.for_config(config_manager.data, Path.cwd()),
        )
        chat_manager = SimpleNamespace(
            model_manager=object(),
            tool_manager=old_tool_manager,
            tool_orchestrator=orchestrator,
        )
        app = SimpleNamespace(
            state=SimpleNamespace(
                config_manager=config_manager,
                tool_manager=old_tool_manager,
                approval_manager=approval_manager,
                tool_orchestrator=orchestrator,
                chat_manager=chat_manager,
            )
        )
        request = SimpleNamespace(app=app)

        response = await config_route.update_config(
            config_route.ConfigUpdateRequest(
                tools={
                    "permissions": {
                        "sandbox": {
                            "workspace_roots": [str(new_workspace)],
                            "protected_paths": ["locked"],
                        }
                    }
                }
            ),
            request,
            config_manager,
        )

        new_tool_manager = app.state.tool_manager
        assert response == {"message": "配置已更新"}
        assert new_tool_manager is not old_tool_manager
        assert old_tool_manager.closed is True
        assert new_tool_manager.initialized is True
        assert app.state.tool_orchestrator is orchestrator
        assert app.state.tool_orchestrator.tool_manager is new_tool_manager
        assert app.state.tool_orchestrator.approval_manager is approval_manager
        assert app.state.chat_manager.tool_orchestrator is orchestrator
        assert app.state.chat_manager.tool_manager is new_tool_manager
        assert app.state.tool_orchestrator.logical_sandbox.workspace_roots == [
            new_workspace.resolve()
        ]
        assert app.state.tool_orchestrator.logical_sandbox.protected_paths == [
            Path("locked")
        ]

    asyncio.run(run())


def test_add_provider_persists_dialog_fields(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr(config_route, "ToolManager", FakeToolManager)
        monkeypatch.setattr(config_route, "ModelManager", FakeModelManager)
        monkeypatch.setattr(config_route, "_sync_runtime_managers", lambda *args: None)

        config_manager = Config(str(tmp_path / "config.json"))
        app = SimpleNamespace(state=SimpleNamespace(config_manager=config_manager))

        await config_route.add_provider(
            config_route.AddProviderRequest(
                id="demo",
                name="Demo",
                base_url="https://example.com/v1",
                api_key="secret",
                models=["alpha"],
                hidden_models=["beta"],
                enabled=True,
                organization="org",
                project="project",
                models_url_override="https://example.com/models",
                custom_user_agent="ChatTree",
            ),
            SimpleNamespace(app=app),
            config_manager,
        )

        provider = config_manager.data["provider"]["demo"]
        assert provider["models"] == ["alpha"]
        assert provider["hidden_models"] == ["beta"]
        assert provider["enabled"] is True
        assert provider["organization"] == "org"
        assert provider["project"] == "project"
        assert provider["models_url_override"] == "https://example.com/models"
        assert provider["custom_user_agent"] == "ChatTree"

    asyncio.run(run())


def test_update_config_stores_global_defaults_and_strips_provider_default(tmp_path, monkeypatch):
    async def run():
        FakeToolManager.instances = []
        monkeypatch.setattr(config_route, "ToolManager", FakeToolManager)
        monkeypatch.setattr(config_route, "ModelManager", FakeModelManager)

        config_manager = Config(str(tmp_path / "config.json"))
        assert config_manager.data["context_window"] is None
        config_manager.data = {
            **config_manager.data,
            "provider": {
                "demo": {
                    "name": "Demo",
                    "models": ["alpha"],
                    "enabled": True,
                    "default_model": "legacy",
                }
            },
            "default_provider": "demo",
            "default_model": "",
        }
        config_manager.save()

        old_tool_manager = FakeToolManager(config_manager.data)
        app = SimpleNamespace(
            state=SimpleNamespace(
                config_manager=config_manager,
                tool_manager=old_tool_manager,
            )
        )

        await config_route.update_config(
            config_route.ConfigUpdateRequest(
                default_model="alpha",
                context_window=400_000,
                model_transport={
                    "first_event_timeout_seconds": 1200,
                    "sse_heartbeat_seconds": 10,
                },
                provider_configs={
                    "demo": {
                        "name": "Demo",
                        "models": ["alpha", "beta"],
                        "enabled": True,
                        "default_model": "should-be-dropped",
                    }
                },
            ),
            SimpleNamespace(app=app),
            config_manager,
        )

        assert config_manager.data["default_model"] == "alpha"
        assert config_manager.data["context_window"] == 400_000
        assert config_manager.data["model_transport"]["first_event_timeout_seconds"] == 1200
        assert config_manager.data["model_transport"]["stream_idle_timeout_seconds"] == 900
        assert config_manager.data["model_transport"]["sse_heartbeat_seconds"] == 10
        assert "default_model" not in config_manager.data["provider"]["demo"]

        current_tool_manager = app.state.tool_manager
        manager_count = len(FakeToolManager.instances)
        await config_route.update_config(
            config_route.ConfigUpdateRequest(context_window=None),
            SimpleNamespace(app=app),
            config_manager,
        )

        assert config_manager.data["context_window"] is None
        assert app.state.tool_manager is current_tool_manager
        assert current_tool_manager.closed is False
        assert len(FakeToolManager.instances) == manager_count

    asyncio.run(run())


def test_global_subagent_settings_persist_and_hot_reload_without_rebuilding(tmp_path, monkeypatch):
    async def scenario():
        config = Config(str(tmp_path / "config.json"))
        original_context = config.data["context_window"]
        tool_manager = FakeToolManager(config.data)
        app = SimpleNamespace(state=SimpleNamespace(tool_manager=tool_manager))
        monkeypatch.setattr(config_route.cfg, "data", config.data)
        for settings in (
            {"provider_id": "other-provider", "model_id": "other-model", "compact_threshold": 64_000},
            {"provider_id": None, "model_id": None, "compact_threshold": 32_000},
            {"provider_id": None, "model_id": None, "compact_threshold": None},
        ):
            await config_route.update_config(
                config_route.ConfigUpdateRequest(subagent=settings), SimpleNamespace(app=app), config,
            )
            assert Config(config.config_path).data["subagent"] == settings
            assert config_route.cfg.data["subagent"] == settings
            assert config.data["context_window"] == original_context
            assert app.state.tool_manager is tool_manager and not tool_manager.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("settings", [
    {"provider_id": "other-provider"},
    {"model_id": "other-model"},
    {"compact_threshold": 0},
    {"compact_threshold": 1.5},
])
def test_subagent_settings_reject_incomplete_model_or_invalid_threshold(settings):
    with pytest.raises(ValidationError):
        config_route.ConfigUpdateRequest(subagent=settings)


@pytest.mark.parametrize("settings", [
    {"request": {"timeout": -1}},
    {"request": {"timeout": 1.5}},
    {"request": {"timeout": False}},
    {"request": {"authentication_failed": 3}},
    {"unexpected_stage": {"network": 1}},
])
def test_model_retry_settings_reject_invalid_categories_or_counts(settings):
    with pytest.raises(ValidationError):
        config_route.ConfigUpdateRequest(model_retries=settings)
