# ADR-0009: Thin LLM provider port

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26

## Context
The system has to be provider- and model-agnostic without hiding the capabilities we rely on: structured output, usage reporting and prompt caching.

## Decision
- A port, `LLMClient.generate_structured(request) -> StructuredResult`, carrying usage, cost inputs and latency.
- Adapters wrap the official SDKs:
  1. **Anthropic**: the first adapter, and the default provider.
  2. **OpenAI**: also usable for any provider exposing an OpenAI-compatible API (base URL configurable at system or org level, never in repo config).
  3. **Gemini**: a native adapter, added if the OpenAI-compatible path proves insufficient for structured output or prompt caching (verify in Phase 5).
  4. Further providers plug in as new adapters registered by name. No core changes needed.
- A model registry held as config data: provider, model ID, prices, limits, capabilities, allowed roles.
- Which model plays which role (primary, critic) at which review level is **configuration**, selectable at system and org level. Repo config may only choose from the org's allowlist.
- No model names in business logic.
- Each adapter passes the same provider contract test suite.

## Alternatives considered
- **LiteLLM:** broad coverage, but a large dependency and supply-chain surface, and leaky abstractions.
- **LangChain:** heavy, and we don't need chains or agents.

## Consequences
- **Advantages:** small, testable, easy to fake.
- **Disadvantages:** each new provider needs an adapter.
- **Risks:** low.
