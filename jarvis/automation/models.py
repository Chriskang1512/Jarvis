from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class WorkflowExecutionStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class WorkflowResolutionStatus(str, Enum):
    RESOLVED = "RESOLVED"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS = "AMBIGUOUS"


class AutomationErrorCode(str, Enum):
    AUTH_FAILED = "AUTH_FAILED"
    CONNECTION_FAILED = "CONNECTION_FAILED"
    WORKFLOW_NOT_FOUND = "WORKFLOW_NOT_FOUND"
    WORKFLOW_AMBIGUOUS = "WORKFLOW_AMBIGUOUS"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"


@dataclass(frozen=True)
class WorkflowDescriptor:
    workflow_id: str
    name: str
    active: bool = True
    provider_metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowResolution:
    status: WorkflowResolutionStatus
    workflow: WorkflowDescriptor | None = None
    candidates: tuple[WorkflowDescriptor, ...] = ()


@dataclass(frozen=True)
class WorkflowExecutionRequest:
    workflow_id: str
    workflow_name: str
    inputs: Mapping[str, Any] = field(default_factory=dict)
    correlation_id: str = ""
    idempotency_key: str = ""


@dataclass(frozen=True)
class WorkflowExecutionResult:
    execution_id: str
    workflow_id: str
    status: WorkflowExecutionStatus
    started_at: str = ""
    finished_at: str = ""
    verified: bool = False
    output: Mapping[str, Any] = field(default_factory=dict)
    provider_metadata: Mapping[str, Any] = field(default_factory=dict)
