# AI usage log

The rules allow any AI tool, and the walkthrough asks where AI helped, where it
was checked and where it wasn't used. This log answers that, day by day.

**Tool used:** Claude (Anthropic), as a pair-programmer with web, docs and
shell access.

## Day 1: 21 Dec 2026

| Task | What AI did | How it was checked |
|---|---|---|
| Reading the brief and rules | Extracted every requirement, the scoring table and FAQ answers; flagged the 26 vs 27 Dec deadline mismatch | Summary checked against the original pages |
| Architecture and stack | Proposed options with trade-offs (see DECISIONS.md) | I chose Python/FastAPI and the provider mix |
| Hosting research | Compared free tiers (Render, Oracle, Neon, Upstash, GCP, AWS) from official docs | Cited sources in the chat |
| Provider API details | Looked up current Gemini OpenAI-compat and Anthropic streaming event docs (Context7) | Tests use Anthropic's own published event sequence |
| Gateway, adapters, eval hooks | Wrote the first version of the code | 15 pytest tests; manual curl streaming check; the official OpenAI Python SDK run against the gateway (plain, stream, tools, bad key) |
| Docs | Drafted README, ARCHITECTURE, this log | To be reviewed by me before submission |

**Not delegated:** choosing the scope and priorities, the provider accounts and
keys, and the final review of every file before submission.
