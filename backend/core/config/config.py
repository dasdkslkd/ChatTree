# config.py - 配置管理（动态提供商）
import os
import json
import tempfile
from pathlib import Path
from typing import Annotated, Dict, Any, Literal, Optional, List
from pydantic import BaseModel, ConfigDict, Field
from backend.core.home import resolve_chattree_home
from backend.core.projects import normalize_projects_config
from .types import ModelProviderConfig, DEFAULT_SUBAGENT_CONCURRENCY_LIMIT


DEFAULT_MODEL_TRANSPORT = {
    'connect_timeout_seconds': 10.0,
    'first_event_timeout_seconds': 900.0,
    'stream_idle_timeout_seconds': 900.0,
    'sse_heartbeat_seconds': 15.0,
    'max_request_retries': 5,
    'max_stream_retries': 5,
    'retry_base_delay_seconds': 2.0,
    'retry_max_delay_seconds': 15.0,
    'retry_jitter_fraction': 0.2,
}

DEFAULT_SUPERVISION_CONFIG = {
    'timed_review': True,
    'review_interval_seconds': 300,
}

def is_configured_model(provider: ModelProviderConfig | None, model_id: str) -> bool:
    return bool(provider and provider.get("enabled") and model_id in (provider.get("models") or []))


RetryCategory = Literal["network", "timeout", "rate_limit", "server_error"]
RetryLimits = dict[RetryCategory, Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)] | None]


class ModelRetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: RetryLimits = Field(default_factory=dict)
    continuation: RetryLimits = Field(default_factory=dict)


def normalize_model_transport(value: Dict[str, Any]) -> Dict[str, float | int]:
    if set(value) != set(DEFAULT_MODEL_TRANSPORT):
        raise ValueError('模型传输配置字段不完整或包含未知字段')
    normalized: Dict[str, float | int] = {}
    for key, default in DEFAULT_MODEL_TRANSPORT.items():
        candidate = value[key]
        normalized[key] = int(candidate) if isinstance(default, int) else float(candidate)

    positive = (
        'connect_timeout_seconds',
        'first_event_timeout_seconds',
        'stream_idle_timeout_seconds',
        'sse_heartbeat_seconds',
    )
    if any(float(normalized[key]) <= 0 for key in positive):
        raise ValueError('模型传输超时和心跳必须大于 0')
    if int(normalized['max_request_retries']) < 0 or int(normalized['max_stream_retries']) < 0:
        raise ValueError('模型请求重试次数不能小于 0')
    if float(normalized['retry_base_delay_seconds']) < 0 or float(normalized['retry_max_delay_seconds']) < 0:
        raise ValueError('模型重试延迟不能小于 0')
    jitter = float(normalized['retry_jitter_fraction'])
    if jitter < 0 or jitter > 1:
        raise ValueError('模型重试抖动比例必须在 0 到 1 之间')
    return normalized

# 旧的预设提供商ID列表，用于迁移检测
_LEGACY_PROVIDER_IDS = {
    'openai', 'azure', 'gemini', 'ollama', 'deepseek',
    'anthropic', 'groq', 'local', 'nvidia'
}

# 新提供商的默认配置模板
_DEFAULT_PROVIDER_TEMPLATE: ModelProviderConfig = {
    'name': '',
    'models': [],
    'api_key': '',
    'base_url': '',
    'organization': '',
    'project': '',
    'hidden_models': [],
    'enabled': False,
    'max_concurrent_subagents': DEFAULT_SUBAGENT_CONCURRENCY_LIMIT,
}

class Config:
    """配置管理器"""

    def __init__(
        self,
        config_path: str | None = None,
        *,
        load_from_disk: bool = True,
    ):
        self.config_path = str(
            Path(config_path)
            if config_path is not None
            else resolve_chattree_home() / "config.json"
        )
        self.data = self._load_config() if load_from_disk else self._fresh_config()

    def _load_config(self) -> Dict[str, Any]:
        """加载配置，如果检测到旧格式则重置"""
        if os.path.exists(self.config_path):
            with open(self.config_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # 检测旧格式（含有预设提供商枚举key）并重置
            if self._is_legacy_config(data):
                data = self._fresh_config()
                self._save_data(data)
            data['model_transport'] = normalize_model_transport(data['model_transport'])
            data['model_retries'] = ModelRetryConfig.model_validate(data.get('model_retries', {})).model_dump()
            experimental = data.setdefault('experimental', {})
            experimental.setdefault('dialogue_history_only', False)
            experimental['supervision'] = {key: experimental.get('supervision', {}).get(key, default)
                                         for key, default in DEFAULT_SUPERVISION_CONFIG.items()}
            normalized_projects = normalize_projects_config(data.get('projects'))
            memory = data.get('memory') if isinstance(data.get('memory'), dict) else {}
            normalized_memory = {'enabled': memory.get('enabled', True) is not False}
            migrate_title_selection = 'conversation_title_provider' in data
            if migrate_title_selection:
                legacy_provider = data.pop('conversation_title_provider')
                data.setdefault('conversation_title_model', (
                    {'provider_id': legacy_provider, 'model_id': 'glm-4.7-flash'} if legacy_provider else None
                ))
            title_model = data.get('conversation_title_model')
            if title_model is not None and 'enabled' not in title_model:
                title_model['enabled'] = True
                migrate_title_selection = True
            if migrate_title_selection or data.get('projects') != normalized_projects or data.get('memory') != normalized_memory:
                data['projects'] = normalized_projects
                data['memory'] = normalized_memory
                self._save_data(data)
            return data
        return self._fresh_config()

    def _is_legacy_config(self, data: Dict[str, Any]) -> bool:
        """检测是否为旧的枚举预设格式"""
        providers = data.get('provider', {})
        return any(pid in _LEGACY_PROVIDER_IDS for pid in providers.keys())

    @staticmethod
    def _fresh_config() -> Dict[str, Any]:
        """返回空白配置"""
        return {
            'provider': {},
            'default_provider': '',
            'default_model': '',
            'default_reasoning_effort': None,
            'default_thinking_enabled': None,
            'conversation_title_model': None,
            'context_window': None,
            'subagent': {'provider_id': None, 'model_id': None, 'compact_threshold': None},
            'experimental': {'supervision': dict(DEFAULT_SUPERVISION_CONFIG), 'dialogue_history_only': False},
            'model_transport': dict(DEFAULT_MODEL_TRANSPORT),
            'model_retries': ModelRetryConfig().model_dump(),
            'dev_environment': {},
            'projects': {},
            'memory': {'enabled': True},
        }

    def _save_data(self, data: Dict[str, Any]):
        """原子替换配置，避免轮换后的订阅凭据被部分写入。"""
        os.makedirs(os.path.dirname(self.config_path) or '.', exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', newline='\n',
                dir=os.path.dirname(self.config_path) or '.', delete=False,
            ) as f:
                temporary = f.name
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(temporary, self.config_path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def save(self):
        """保存当前配置到磁盘"""
        self._save_data(self.data)

    def get_provider_config(self, provider: str) -> Optional[ModelProviderConfig]:
        """获取提供商配置，不存在则返回 None"""
        return self.data['provider'].get(provider)

    def get_all_providers(self) -> Dict[str, ModelProviderConfig]:
        """获取所有已配置的提供商"""
        return self.data.get('provider', {})

    def add_provider(self, provider_id: str, config: Dict[str, Any]):
        """添加新提供商"""
        # 合并默认模板，确保所有字段存在
        merged = {**_DEFAULT_PROVIDER_TEMPLATE, **config}
        self.data['provider'][provider_id] = merged
        self.save()

    def delete_provider(self, provider_id: str) -> bool:
        """删除提供商，返回是否成功"""
        if provider_id not in self.data['provider']:
            return False
        del self.data['provider'][provider_id]
        # 如果删除的是默认提供商，清空默认
        if self.data.get('default_provider') == provider_id:
            providers = list(self.data['provider'].keys())
            self.data['default_provider'] = providers[0] if providers else ''
            self.data['default_model'] = ''
        title_model = self.data.get('conversation_title_model')
        if title_model and title_model.get('provider_id') == provider_id:
            title_model.update(provider_id=None, model_id=None)
        self.save()
        return True

    def set_default_provider(self, provider_id: str):
        """设置默认提供商"""
        self.data['default_provider'] = provider_id
        self.save()

# Runtime code imports this shared object, but the Server binds its on-disk data
# only after acquiring the CHATTREE_HOME lock during startup.
cfg = Config(load_from_disk=False)
