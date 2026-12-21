# ADR-0009: Thin LLM provider port

- **Status:** Approved (owner, 2026-11-26)
- **Date:** 2026-11-26, order of adapters changed 2026-12-12 (D31, D34), choice of provider added 2026-12-13 (D32)

## Context
The system has to be provider- and model-agnostic without hiding the capabilities we rely on: structured output, usage reporting and prompt caching.

## Decision
- A port, `LLMClient.generate_structured(request) -> StructuredResult`, carrying usage, cost inputs and latency.
- Adapters wrap the official SDKs:
  1. **Anthropic**: the first adapter, and the default provider.
  2. **Gemini**: a native adapter. The first plan was to reach Gemini through its OpenAI-compatible layer, but that layer is in beta and Google recommends its own API for new projects.
  3. **OpenRouter** (Phase 5b): one key for many models, for comparing them. Each model is pinned to one named company, because OpenRouter would otherwise choose who receives the code.
  4. **OpenAI**: decided in 5b, if OpenRouter does not cover it.
  5. Further providers plug in as new adapters registered by name. No core changes needed.
- A model registry held as config data: provider, model ID, prices, limits, capabilities, allowed roles.
- Which model plays which role (primary, critic) at which review level is **configuration**, selectable at system and org level. Repo config may only choose from the org's allowlist.
- The configured model decides the provider, and with it who receives the code. If that provider has no key but another one does, the worker does not start. It never switches to another provider by itself.
- Which providers may receive code from private repositories is a list in the registry. A provider that is not on it gets public code only; today only Anthropic is on it (D32). Whether a repository is private is read from GitHub right before each call, and unknown counts as private.
- No model names in business logic.
- Each adapter passes the same provider contract test suite.

## Alternatives considered
- **LiteLLM:** broad coverage, but a large dependency and supply-chain surface, and leaky abstractions.
- **LangChain:** heavy, and we don't need chains or agents.

## Consequences
- **Advantages:** small, testable, easy to fake.
- **Disadvantages:** each new provider needs an adapter.
- **Risks:** low.
