# Jarvis Bugfix — Conversational Fallback Factual Grounding

## Status

Implemented and runtime-evidence verified independently of v1.6 Sprint 2.

## Problem

A resolved request can still require facts that Jarvis cannot verify. When Planner returns no executable plan, the conversational LLM fallback must not treat its model knowledge or retrieved Memory as factual authority.

`Resolved Input != Grounded Answer`

## Runtime contract

The no-plan route is:

`Input Resolution -> Planner(No Plan) -> Fallback Classifier -> Grounding Gate -> General LLM | Grounded Response | Safe Unknown`

Classifications are typed as `CONVERSATIONAL`, `CREATIVE`, `KNOWLEDGE_STABLE`, and `FACTUAL_GROUNDING_REQUIRED`.

Factual requests require a usable grounding source. Tool/provider results, verified artifacts/results, explicit user content, and trusted provenance-bearing Memory can be candidates. Unverified Memory alone is never sufficient. Entity identity must also match the evidence when an entity surface is available.

When no sufficient evidence exists, the gate returns `SAFE_UNKNOWN` without calling the LLM. List-based recommendation requests use a deterministic selection from the supplied evidence so an out-of-list title cannot be introduced.

## Boundaries

- Input Resolution states are unchanged.
- Planner behavior and TaskGraph construction are unchanged.
- Plugin Platform contracts are unchanged.
- This change adds no web, music, Spotify, or knowledge provider.
- Grounding evidence does not grant Permission or execution authority.

## Observability

Timeline events cover classification, grounding checks, grounded generation, blocked ungrounded responses, and fallback completion. The Dashboard projection counts factual grounding requirements, grounded fallbacks, blocked ungrounded fallbacks, entity verification failures, memory-only attempts, and safe-unknown responses.

## Acceptance evidence

Run `python scripts/run_fallback_grounding_evidence.py`. The generated report is `output/conversational_fallback_grounding_evidence.json`.
