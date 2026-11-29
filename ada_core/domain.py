"""Immutable values crossing capability boundaries, independent of SDK types."""

from dataclasses import dataclass
from enum import Enum
from typing import Literal


class TurnMode(str, Enum):
    CASUAL = "casual"
    TASK = "task"
    REASONING = "reasoning"


class SessionMode(str, Enum):
    EPHEMERAL = "ephemeral"
    PERSISTENT = "persistent"


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    mode: SessionMode
    title: str
    created_at: str
    updated_at: str
    message_count: int


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str


@dataclass(frozen=True)
class CompletionRequest:
    messages: tuple[ChatMessage, ...]
    mode: TurnMode = TurnMode.TASK
    model: str = ""
    temperature: float = 0.7
    max_tokens: int = 1024

    def __post_init__(self) -> None:
        object.__setattr__(self, "messages", tuple(self.messages))


@dataclass(frozen=True)
class CompletionResponse:
    text: str
    model: str
    finish_reason: str = "stop"


@dataclass(frozen=True)
class MemoryItem:
    category: str
    key: str
    value: str


@dataclass(frozen=True)
class SpeechOutputReport:
    success: bool
    engine: str
    completed_chunks: int
    stage: str = "complete"
    error: str = ""


@dataclass(frozen=True)
class WebNavigationRequest:
    url: str
    task: str


@dataclass(frozen=True)
class WebNavigationResponse:
    text: str
    url: str


@dataclass(frozen=True)
class AuthorizedProject:
    project_id: str
    alias: str
    canonical_path: str
    created_at: str
    last_used_at: str


@dataclass(frozen=True)
class AgentTaskRequest:
    project_id: str
    project_alias: str
    project_path: str
    prompt: str
    session_id: str = ""


@dataclass(frozen=True)
class AgentEvent:
    kind: Literal["log", "files", "diff", "permission_asked", "completed", "error"]
    payload: dict[str, object]


@dataclass(frozen=True)
class AgentPermissionDecision:
    permission_id: str
    decision: Literal["approve", "reject"]
