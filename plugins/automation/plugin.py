"""Production external automation Plugin using the n8n provider boundary."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

from jarvis.automation import (
    WorkflowDescriptor, WorkflowExecutionRequest, WorkflowExecutionResult,
    WorkflowExecutionStatus, WorkflowResolution, WorkflowResolutionStatus,
)
from jarvis.debug_trace import trace_event
from jarvis.plugins.sdk import JarvisPlugin, PluginCapability, PluginProviderFailure


def _iso_now():
    return datetime.now(timezone.utc).isoformat()


def _status(value):
    normalized = str(value or "UNKNOWN").upper()
    aliases = {"OK": "SUCCESS", "COMPLETED": "SUCCESS", "ERROR": "FAILED", "CANCELED": "CANCELLED"}
    try:
        return WorkflowExecutionStatus(aliases.get(normalized, normalized))
    except ValueError:
        return WorkflowExecutionStatus.UNKNOWN


def _workflow_identity(value):
    """Normalize user-facing workflow aliases without inventing provider IDs."""
    normalized = str(value or "").strip().casefold()
    normalized = normalized.replace("테스트", "test")
    tokens = tuple(
        token for token in re.split(r"[^a-z0-9가-힣]+", normalized)
        if token and token not in {"automation", "workflow", "자동화", "워크플로우", "jarvis"}
    )
    return " ".join(tokens)


class N8nAutomationProvider:
    provider_name = "n8n"

    def __init__(self, context):
        values = dict(context.settings.get("automation.n8n", {}) or {})
        self.http = context.http
        self.base_url = str(values.get("base_url", "")).rstrip("/")
        self.timeout = float(values.get("timeout_seconds", 30))
        self.api_key = str(context.secrets.get("api_key") or "")
        self.webhook_secret = str(context.secrets.get("webhook_secret") or "")
        try:
            raw = json.loads(str(values.get("workflows_json", "[]") or "[]"))
        except (TypeError, ValueError) as error:
            raise ValueError("N8N_WORKFLOWS_JSON must be valid JSON.") from error
        self.workflows = tuple(
            WorkflowDescriptor(
                str(item.get("id", "")), str(item.get("name", "")), bool(item.get("active", True)),
                {"webhook_path": str(item.get("webhook_path", ""))},
            ) for item in raw if item.get("id") and item.get("name")
        )
        self.executions = {}
        self.last_execution = None

    def list_workflows(self):
        return self.workflows

    def get_workflow(self, workflow_id):
        return next((item for item in self.workflows if item.workflow_id == str(workflow_id)), None)

    def resolve(self, name):
        wanted = str(name or "").strip().casefold()
        matches = tuple(item for item in self.workflows if item.name.casefold() == wanted)
        if not matches:
            canonical_wanted = re.sub(r"\s*(?:자동화|워크플로우|workflow)\s*$", "", wanted).strip()
            matches = tuple(item for item in self.workflows if item.name.casefold() == canonical_wanted)
        if not matches and _workflow_identity(wanted):
            identity = _workflow_identity(wanted)
            matches = tuple(
                item for item in self.workflows
                if _workflow_identity(item.name) == identity
            )
        if not matches:
            return WorkflowResolution(WorkflowResolutionStatus.NOT_FOUND)
        if len(matches) > 1:
            return WorkflowResolution(WorkflowResolutionStatus.AMBIGUOUS, candidates=matches)
        return WorkflowResolution(WorkflowResolutionStatus.RESOLVED, workflow=matches[0])

    def run_workflow(self, request):
        workflow = self.get_workflow(request.workflow_id)
        if not workflow or not workflow.active:
            raise PluginProviderFailure("WORKFLOW_NOT_FOUND")
        path = str(workflow.provider_metadata.get("webhook_path", ""))
        if not self.base_url or not path:
            raise PluginProviderFailure("CONNECTION_FAILED")
        headers = {"X-Jarvis-Correlation-Id": request.correlation_id,
                   "X-Idempotency-Key": request.idempotency_key}
        if self.webhook_secret:
            headers["X-Jarvis-Secret"] = self.webhook_secret
        trace_event("automation_execution_requested", workflowId=workflow.workflow_id,
                    correlationId=request.correlation_id)
        try:
            status_code, value = self.http.request_json(
                "POST", urljoin(self.base_url + "/", path.lstrip("/")), headers=headers,
                payload={"workflow_id": workflow.workflow_id, "workflow_name": workflow.name,
                         "inputs": dict(request.inputs), "correlation_id": request.correlation_id,
                         "idempotency_key": request.idempotency_key}, timeout=self.timeout,
            )
        except Exception as error:
            raise PluginProviderFailure("CONNECTION_FAILED") from error
        execution_id = str(value.get("execution_id") or value.get("executionId") or "")
        result = WorkflowExecutionResult(
            execution_id, workflow.workflow_id, _status(value.get("status")),
            str(value.get("started_at", "") or _iso_now()), str(value.get("finished_at", "")),
            bool(execution_id and _status(value.get("status")) == WorkflowExecutionStatus.SUCCESS),
            dict(value.get("data", {}) or {}), {"http_status": status_code},
        )
        if not execution_id:
            raise PluginProviderFailure("VERIFICATION_FAILED")
        self.executions[execution_id] = result
        self.last_execution = result
        trace_event("automation_execution_started", workflowId=workflow.workflow_id, executionId=execution_id)
        return result

    def get_execution(self, execution_id):
        if self.api_key and self.base_url:
            try:
                _, value = self.http.request_json(
                    "GET", f"{self.base_url}/api/v1/executions/{execution_id}",
                    headers={"X-N8N-API-KEY": self.api_key}, timeout=self.timeout,
                )
                status = _status(value.get("status") or ("SUCCESS" if value.get("finished") else "RUNNING"))
                prior = self.executions.get(str(execution_id))
                return WorkflowExecutionResult(
                    str(execution_id), str(value.get("workflowId") or getattr(prior, "workflow_id", "")), status,
                    str(value.get("startedAt", "")), str(value.get("stoppedAt", "")),
                    status == WorkflowExecutionStatus.SUCCESS, {}, {"provider_checked": True},
                )
            except Exception as error:
                raise PluginProviderFailure("CONNECTION_FAILED") from error
        return self.executions.get(str(execution_id))


def _result(value):
    if value is None:
        return None
    if isinstance(value, WorkflowDescriptor):
        return {"workflow_id": value.workflow_id, "name": value.name, "active": value.active}
    return {
        "execution_id": value.execution_id, "workflow_id": value.workflow_id,
        "status": value.status.value, "started_at": value.started_at,
        "finished_at": value.finished_at, "verified": value.verified,
        "data": dict(value.output), "provider_metadata": dict(value.provider_metadata),
    }


class Capability(PluginCapability):
    def __init__(self, capability_id, provider):
        self.id, self.provider = capability_id, provider

    def execute(self, input_data, context):
        if self.id == "automation.workflow.list":
            return {"workflows": [_result(item) for item in self.provider.list_workflows()]}
        if self.id == "automation.workflow.get":
            return {"workflow": _result(self.provider.get_workflow(input_data.get("workflow_id")))}
        if self.id == "automation.execution.get":
            result = self.provider.get_execution(input_data.get("execution_id"))
            if result is None:
                raise PluginProviderFailure("EXECUTION_NOT_FOUND")
            return _result(result)
        resolution = self.provider.resolve(input_data.get("workflow_name"))
        trace_event("automation_workflow_resolved", status=resolution.status.value,
                    candidateCount=len(resolution.candidates))
        if resolution.status != WorkflowResolutionStatus.RESOLVED:
            raise PluginProviderFailure("WORKFLOW_" + resolution.status.value)
        request = WorkflowExecutionRequest(
            resolution.workflow.workflow_id, resolution.workflow.name,
            dict(input_data.get("inputs", {}) or {}), str(input_data.get("correlation_id", "")),
            str(input_data.get("idempotency_key", "")),
        )
        result = self.provider.run_workflow(request)
        checked = self.provider.get_execution(result.execution_id)
        if checked is None or not checked.verified or checked.status != WorkflowExecutionStatus.SUCCESS:
            trace_event("automation_execution_failed", executionId=result.execution_id,
                        reason="VERIFICATION_FAILED")
            raise PluginProviderFailure("VERIFICATION_FAILED")
        trace_event("automation_execution_completed", executionId=checked.execution_id,
                    workflowId=checked.workflow_id, verified=True)
        return _result(checked)


class Plugin(JarvisPlugin):
    def initialize(self, context):
        super().initialize(context)
        self.provider = N8nAutomationProvider(context)
        self._degraded = False

    def get_capabilities(self):
        return tuple(Capability(item, self.provider) for item in (
            "automation.workflow.list", "automation.workflow.get",
            "automation.workflow.run", "automation.execution.get",
        ))

    def record_provider_failure(self, capability_id, error):
        self._degraded = True

    def health(self):
        connected = bool(self.provider.base_url and self.provider.workflows)
        recent = _result(self.provider.last_execution) if self.provider.last_execution else None
        return {"health": "DEGRADED" if self._degraded or not connected else "HEALTHY",
                "auth": "CONNECTED" if connected else "ACTION_REQUIRED",
                "connection": "CONNECTED" if connected else "ERROR",
                "providerHealth": {"n8n": "CONNECTED" if connected else "ERROR"},
                "recentExecution": recent}
