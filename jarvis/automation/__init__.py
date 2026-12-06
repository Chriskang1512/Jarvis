"""Provider-neutral external automation contracts."""

from .models import (
    AutomationErrorCode, WorkflowDescriptor, WorkflowExecutionRequest,
    WorkflowExecutionResult, WorkflowExecutionStatus, WorkflowResolution,
    WorkflowResolutionStatus,
)
from .provider import AutomationProvider

__all__ = [
    "AutomationErrorCode", "AutomationProvider", "WorkflowDescriptor",
    "WorkflowExecutionRequest", "WorkflowExecutionResult", "WorkflowExecutionStatus",
    "WorkflowResolution", "WorkflowResolutionStatus",
]
