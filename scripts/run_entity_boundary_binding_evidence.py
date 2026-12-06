"""Generate evidence for entity boundary and capability input binding."""

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from jarvis.capability_planning import RulePlanner
from jarvis.goals import EntityReference, SemanticContext
from tests.test_capability_aware_planner import goal, planned, request


def bindings(result):
    contact, calendar = result.graph.nodes
    return {
        "contactQuery": contact.inputs["query"].value,
        "eventTitle": calendar.inputs["title"].value,
        "participantsSource": calendar.inputs["participants"].source_node_id,
        "entityResolution": contact.metadata["entityResolution"],
        "planningConfidence": result.confidence,
    }


def main():
    text = "내일 오후3시에 아야만나기 일정등록해야"
    unresolved = goal(text, "calendar", time_value="15:00:00")
    unresolved_result = planned(unresolved)
    unresolved_binding = bindings(unresolved_result)

    verified_context = SemanticContext(
        domain="calendar",
        slots=unresolved.context.slots,
        entities=(EntityReference("person", "아야", entity_id="person_aya", mention="아야"),),
        temporal=unresolved.context.temporal,
    )
    verified = unresolved.__class__(
        goal_id=unresolved.goal_id,
        original_input=unresolved.original_input,
        objective=unresolved.objective,
        success_criteria=unresolved.success_criteria,
        context=verified_context,
        confidence=unresolved.confidence,
        created_at=unresolved.created_at,
    )
    verified_binding = bindings(RulePlanner().plan(request(verified)))
    scenarios = [
        {"name": "Person boundary", "passed": unresolved_binding["contactQuery"] == "아야", "actual": unresolved_binding["contactQuery"]},
        {"name": "Event title boundary", "passed": unresolved_binding["eventTitle"] == "아야 만나기", "actual": unresolved_binding["eventTitle"]},
        {"name": "Surface is not verified entity", "passed": unresolved_binding["entityResolution"] == "provider_required" and unresolved_binding["planningConfidence"] < 1.0, "binding": unresolved_binding},
        {"name": "Canonical entity verified", "passed": verified_binding["entityResolution"] == "verified" and verified_binding["planningConfidence"] == 1.0, "binding": verified_binding},
    ]
    report = {"bugfix": "Entity Boundary & Capability Input Binding", "input": text, "scenarios": scenarios, "finalGate": all(item["passed"] for item in scenarios)}
    output = ROOT / "output" / "entity_boundary_binding_evidence.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"EVIDENCE_PATH={output}")
    raise SystemExit(0 if report["finalGate"] else 1)


if __name__ == "__main__":
    main()
