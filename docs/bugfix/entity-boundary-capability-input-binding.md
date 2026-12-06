# Jarvis v1.6 Bugfix — Entity Boundary & Capability Input Binding

## Status

Implemented independently of the Conversational Fallback Grounding bugfix and v1.6 Sprint 2.

## Reproduction

Input: `내일 오후3시에 민수만나기 일정등록해야`

The Planner previously bound `민수만나기` as the `contacts.search` query. Google Contacts correctly returned zero results, verification stopped the graph, and no calendar write occurred. The defect was in semantic boundary extraction and Planner input binding, not provider authentication.

## Contract

- Person surface: `민수`
- Event title: `민수 만나기`
- `contacts.search.query`: person surface only
- `calendar.create_event.title`: event title only
- `calendar.create_event.participants`: resolved output of `contacts.search`

A surface string is not a resolved entity. Until a canonical entity ID exists, the contact node records `entityResolution=provider_required`, and Planner confidence is capped below certainty. A canonical ID changes the state to `verified`.

Provider lookup failure continues to fail verification and stop the graph before `calendar.create_event`. Failed execution Memory remains non-authoritative under the existing `PROMOTED Memory != Truth` contract.

## Boundaries

- No Google Contacts provider change
- No authentication change
- No Grounding fallback change
- No Permission or verification weakening
- No new InputResolution status

## Verification

Run `python scripts/run_entity_boundary_binding_evidence.py` with the predefined test fixtures. Evidence is written to `output/entity_boundary_binding_evidence.json`.
