# types.py - 更新类型定义
from typing import List, Optional, Dict, Any, Union, AsyncIterator, Awaitable, TypeVar
from enum import Enum
import asyncio
from typing_extensions import TypedDict, Required, NotRequired

# 持久化 schema 版本。新写入打此版本；加载时若数据版本高于此值则拒绝。
SCHEMA_VERSION = 1
DEFAULT_SUBAGENT_CONCURRENCY_LIMIT = 4


class Role(str, Enum):
    """消息角色枚举"""
    SYSTEM = "system"
    USER = "user"
    NOTIFY = "notify"
    ASSISTANT = "assistant"
    TOOL = "tool"

ModelProvider = str  # 自定义提供商ID，不再使用枚举


class ModelProtocol(str, Enum):
    """ChatTree 已实现的线协议。"""
    OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"
    OPENAI_RESPONSES = "openai_responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    GEMINI_GENERATE_CONTENT = "gemini_generate_content"


class ReasoningProfile(TypedDict, total=False):
    """模型推理状态在原生协议中的载体与回传规则。"""
    name: str
    carrier: str
    history_policy: str
    strict: bool
    controls: Dict[str, Any]


class ModelRoute(TypedDict, total=False):
    """一次模型步骤固定使用的模型级协议路由。"""
    route_id: Required[str]
    provider_id: Required[str]
    model_id: Required[str]
    protocol: Required[str]
    endpoint: Required[str]
    capabilities: Dict[str, Any]
    reasoning_profile: ReasoningProfile


class ModelStateItem(TypedDict, total=False):
    """仅保存协议无法从消息、推理和工具事实重建的续接状态。"""
    id: Required[str]
    route_id: Required[str]
    index: Required[int]
    round_index: Required[int]
    kind: Required[str]
    native_payload: Required[Dict[str, Any]]


class ProviderOutputItem(ModelStateItem, total=False):
    """适配器在当前流内产生的原生输出及其最小持久化投影。"""
    display_text: str
    tool_call_ids: List[str]
    state_payload: Dict[str, Any]

class InputTokenBreakdown(TypedDict):
    """当前模型请求各输入来源的词元估算，不参与累计计费。"""
    history: int
    user_input: int
    system_prompt: int
    dynamic_prompt: int
    tool_schema: int


class UsageInfo(TypedDict, total=False):
    """Unified token usage; raw keeps provider-specific fields."""
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    input_breakdown: InputTokenBreakdown
    source: str
    raw: Dict[str, Any]

class NodeUsage(TypedDict, total=False):
    """Layered usage snapshot stored on each conversation node."""
    turn_usage: UsageInfo
    branch_usage: UsageInfo
    active_context_usage: UsageInfo

class GenerationInfo(TypedDict, total=False):
    """消息生成信息"""
    duration_ms: int  # 生成用时（毫秒）
    status: str  # 生成状态：completed, error, stopped
    error_message: Optional[str]  # 错误信息
    finish_reason: Optional[str]  # 上游结束原因
    tokens_used: int  # 使用的token数


    usage_info: UsageInfo

class Message(TypedDict, total=False):
    record_index: int  # 规范日志中的记录顺序，用于节点内消息和压缩条目排序。
    """基础消息类型"""
    id: Required[str]
    role: Required[Role]
    content: Required[Any]
    subtype: Optional[str]  # 系统事件子类型，例如 compact_boundary
    node_id: Optional[str]  # 所在对话树节点ID
    parent_node_id: Optional[str]  # 父节点ID
    name: Optional[str]
    tool_calls: Optional[List[Dict[str, Any]]]
    tool_call_id: Optional[str]
    reasoning: Optional[str]  # 推理/思考轨迹（未来推理模型填充）
    timestamp: Required[float]
    generation_info: Optional[GenerationInfo]  # 生成信息（仅助手消息有，可选）
    context_usage: Optional[NodeUsage]  # 所在节点的分层上下文 usage 快照
    compact_metadata: Optional[Dict[str, Any]]  # compact boundary 元数据
    is_visible_in_transcript_only: Optional[bool]  # UI/transcript 可见，语义上是恢复上下文
    import_files: Optional[List[Dict[str, Any]]]  # 用户显式引用的导入文件元数据
    image_refs: Optional[List[Dict[str, Any]]]  # 用户附件或工具结果的不可变图片对象引用
    tool_permission_mode: Optional[str]  # 所在节点的工具审批模式
    task_context_mode: Optional[str]
    model_route_id: Optional[str]
    model_round_index: Optional[int]
    model_state_items: Optional[List[ModelStateItem]]

class ConversationTreeNode(TypedDict):
    """对话树节点。只保存树结构和 turn 级运行属性，消息事实不写入 node。"""
    id: str
    parent_id: Optional[str]
    children_ids: List[str]
    timestamp: int
    model_id: Optional[str]
    tool_permission_mode: Optional[str]
    task_context_mode: str
    total_tokens: int

    branch_usage_info: UsageInfo
    usage: NodeUsage

class ConversationMetadata(TypedDict, total=False):
    """对话元数据"""
    id: str
    title: str
    created_at: int
    updated_at: int
    total_tokens: Dict[str, int]
    model_id: Optional[str]       # 当前对话使用的模型ID
    provider_id: Optional[str]    # 当前对话使用的提供商ID
    reasoning_effort: Optional[str]   # 当前对话的推理强度档位（None=不发送）
    thinking_enabled: Optional[bool]  # 当前对话的思考模式开关（None=不发送）
    schema_version: Optional[int] # 持久化 schema 版本
    sidebar_parent_id: Optional[str] # 侧边对话关联的主对话
    supervised: bool             # 固定监督与执行双角色
    supervision_locked: bool    # 首条消息已接收，禁止切换模式和分支
    dialogue_history_only: bool  # 创建时确定，整棵对话树共用。
    workspace: Dict[str, Any] # 对话绑定的工作区快照
    selected_system_prompt: Dict[str, Any] # 选中的系统提示词快照

class ConversationData(TypedDict):
    """对话数据类型"""
    metadata: ConversationMetadata
    nodes: List[ConversationTreeNode]
    current_node_id: Optional[str]
    root_node_id: Optional[str]

class ModelProviderConfig(TypedDict, total=False):
    """供应商连接配置。协议由模型路由决定。"""
    name: Optional[str]
    models: List[str]
    api_key: str
    base_url: str
    organization: Optional[str]
    project: Optional[str]
    hidden_models: List[str]  # 被隐藏的模型名称列表
    enabled: bool
    max_concurrent_subagents: int
    # 订阅登录（与 api_key 二选一）：chatgpt/copilot 使用开放授权；claude 复用命令行凭据
    auth: Dict[str, Any]
    # 覆写 /v1/models 端点；为空时按 base_url 自动构造候选列表
    models_url_override: str
    # 自定义 User-Agent：部分端点（如 Kimi Coding Plan）有 UA 白名单
    custom_user_agent: str
    # 反向代理来源标识：'reverse_proxy' 表示由 launcher 通过 SSH 反向隧道注入
    source: str
    # 自动探测得到的模型级协议格式：{模型名: {protocol, endpoint, base_url}}
    model_routes: Dict[str, Dict[str, Any]]

# class MultiModelConfig(TypedDict, total=False):
#     """多模型配置"""
#     models: Dict[str, ModelConfig]
#     default_model: str
#     save_history: bool
#     max_history_messages: int

class StreamStatus(str, Enum):
    """流状态枚举"""
    START = "start"
    CONTENT = "content" 
    COMPLETE = "complete"
    ERROR = "error"
    STOPPED = "stopped"

_T = TypeVar("_T")


class StreamController:
    """流控制器，用于终止和管理活跃流"""
    def __init__(self, node_id: str, conversation_id: str, run_id: Optional[str] = None):
        self.node_id = node_id
        self.conversation_id = conversation_id
        self.run_id = run_id
        self.retry_count = 0
        self._is_stopped = False
        self._lock = asyncio.Lock()
        self.input_received = asyncio.Event()

    async def wait_with_input(self, operation: Awaitable[_T]) -> tuple[bool, Optional[_T]]:
        """新用户输入让回等待，不停止等待对象所代表的后台任务。"""
        task = asyncio.ensure_future(operation)
        incoming = asyncio.create_task(self.input_received.wait())
        try:
            done, _ = await asyncio.wait({task, incoming}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return False, task.result()
            return True, None
        finally:
            for pending in (task, incoming):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, incoming, return_exceptions=True)

    async def response_until_input(self, stream: AsyncIterator["StreamChunk"]) -> AsyncIterator["StreamChunk"]:
        try:
            while True:
                if self.input_received.is_set():
                    await stream.aclose()
                    yield StreamChunk(event_type="input_received")
                    return
                try:
                    interrupted, chunk = await self.wait_with_input(anext(stream))
                except StopAsyncIteration:
                    return
                if interrupted:
                    await stream.aclose()
                    yield StreamChunk(event_type="input_received")
                    return
                yield chunk
                # 原生状态和完整工具调用在响应结束后输出，须一起提交，不能截成残缺调用。
                if chunk.get("output_item") or chunk.get("tool_calls"):
                    async for completed in stream:
                        yield completed
                    return
        finally:
            await stream.aclose()
    
    async def stop(self):
        """标记为停止"""
        async with self._lock:
            self._is_stopped = True
    
    async def is_stopped(self) -> bool:
        """检查是否已停止"""
        async with self._lock:
            return self._is_stopped

# 扩展StreamChunk，添加token统计
class StreamChunk(TypedDict, total=False):
    """流式数据块

    模型文本事件使用明确的 event_type + text；content 仅用于 start/terminal
    等流控制投影。provider 完成的工具调用使用 tool_calls，规范 run 工具事件
    使用 event_type + payload，二者不会交叉复用字段。
    """
    status: StreamStatus
    content: Optional[str]
    node_id: Optional[str]
    anchor_node_id: Optional[str]
    target_node_id: Optional[str]
    run_id: Optional[str]
    assistant_message_id: Optional[str]
    stream_revision: Optional[int]
    conversation_id: Optional[str]
    error: Optional[str]
    tokens_used: int  # 当前chunk的token数
    event_type: Optional[str]
    text: Optional[str]                  # reasoning/content/process-content 增量的唯一文本字段
    tool_calls: Optional[List[Dict[str, Any]]]  # provider 缓冲完成后的工具调用列表
    payload: Optional[Dict[str, Any]]    # 规范 run 事件 payload
    plan_id: Optional[str]
    tool_permission_mode: Optional[str]  # 当前节点工具权限模式发生变化时随流同步
    task_context_mode: Optional[str]
    metadata: Optional[Dict[str, Any]]
    output_item: Optional[ProviderOutputItem]

    usage_info: UsageInfo
    generation_rate: Optional[Dict[str, float]]  # 服务端按实时输出采样得到的每秒词元数

class StreamResult(TypedDict):
    """流最终结果"""
    content: str
    node_id: str
    conversation_id: str
    is_stopped: bool  # 是否被手动终止
