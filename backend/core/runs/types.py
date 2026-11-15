from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from time import time
from typing import Any, Dict, Optional

from typing_extensions import NotRequired, TypedDict


class RunKind(str, Enum):
    CHAT = "chat"
    SIDE_QUESTION = "side_question"
    SUBAGENT = "subagent"
    COMMAND = "command"
    WORKFLOW = "workflow"
    WORKFLOW_STEP = "workflow_step"
    DIRECT_RESPONSE = "direct_response"


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    STOPPING = "stopping"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"


FINISHED_RUN_STATUSES = {
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.INTERRUPTED,
    RunStatus.STOPPED,
}


RETRYABLE_RUN_STATUSES = frozenset({
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.INTERRUPTED,
})


class TerminalRunResult(TypedDict):
    status: str
    content: NotRequired[str]
    result: NotRequired[Any]
    error: NotRequired[str]
    task_outcome: NotRequired[Dict[str, Any]]


@dataclass
class RunRecord:
    run_id: str
    conversation_id: str
    kind: RunKind
    status: RunStatus = RunStatus.QUEUED
    anchor_node_id: Optional[str] = None
    target_node_id: Optional[str] = None
    created_by_run_id: Optional[str] = None
    cancellation_parent_run_id: Optional[str] = None
    summary: str = ""
    stream_revision: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time)
    updated_at: float = field(default_factory=time)
    finished_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["status"] = self.status.value
        return data


@dataclass
class RunStreamEvent:
    run_id: str
    stream_revision: int
    payload: Dict[str, Any]
    created_at: float = field(default_factory=time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "stream_revision": self.stream_revision,
            "payload": self.payload,
            "created_at": self.created_at,
        }
