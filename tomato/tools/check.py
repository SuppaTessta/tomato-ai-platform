"""Do all our keys work, and does the cache judge meaning well? Run this once on the server:

    docker compose run --rm gateway python -m tomato.tools.check

It asks every configured model one tiny question. Then it puts pairs of questions through the
cache's locks: some mean the same, some only look alike. Costs less than one rupee.
"""

from __future__ import annotations

import asyncio
import re
import time

from tomato.catalog import cost_inr
from tomato.config import get_settings
from tomato.embeddings import build_embedder
from tomato.gateway.cache import judge_question, may_mean_the_same
from tomato.gateway.routing import candidates
from tomato.providers import build_providers

# (question, question, may they share one answer?)
PAIRS = [
    ("How do I cancel my order?", "I want to cancel my order, what do I have to do?", True),
    ("Where is my food?", "My food hasn't arrived yet, where is it?", True),
    ("Do you deliver after midnight?", "Can I order something at 1 in the night?", True),
    ("How long does a refund take?", "When will I get my refund?", True),
    ("What is the capital of France?", "Tell me the capital city of France", True),
    ("Mera refund kab aayega?", "When will my refund come?", True),
    ("What is the capital of France?", "What is the capital of Germany?", False),
    ("How do I cancel my order?", "How do I track my order?", False),
    ("Is the biryani served with raita?", "Is the biryani served without raita?", False),
    ("Refund for order 123", "Refund for order 456", False),
    ("Show me veg pizzas under 200", "Show me veg pizzas under 500", False),
    ("Can I pay in cash?", "Can I pay by card?", False),
    ("Is the paneer tikka spicy?", "Is the chicken tikka spicy?", False),
    ("How do I add a tip?", "How do I remove a tip?", False),
]


async def check_models(settings, providers) -> None:
    print("\nMODELS")
    for name, provider in providers.items():
        for model in provider.config.models:
            started = time.perf_counter()
            try:
                r = await asyncio.wait_for(provider.chat({"model": model.name, "max_tokens": 20, "messages": [
                    {"role": "user", "content": "Reply with the single word: ready"}]}), 60)
                usage = r["usage"]
                inr = cost_inr(name, model.name, usage["prompt_tokens"], usage["completion_tokens"], settings.usd_inr)
                result = f"ok    {r['choices'][0]['message'].get('content')!r:12} ₹{inr:.5f}"
            except Exception as e:  # noqa: BLE001
                result = f"FAILED  {str(e) or repr(e)}"[:200]
            print(f"  {name + '/' + model.name:38} {time.perf_counter() - started:5.1f} s  {result}")


async def check_cache(settings, providers) -> None:
    embedder = build_embedder(settings)
    if embedder is None:
        print("\nCACHE  no GEMINI_API_KEY: only questions with exactly the same words will be found")
        return

    async def judge(a: str, b: str) -> bool:
        target = candidates("auto", "cheapest", providers, None, None)[0]
        r = await target.provider.chat({**judge_question(a, b), "model": target.model})
        return bool(re.fullmatch(r"\W*yes\W*", r["choices"][0]["message"].get("content") or "", re.IGNORECASE))

    print(f"\nCACHE  embeddings: {embedder.model}\n  should  similarity  numbers+not  judge  result")
    for a, b, same in PAIRS:
        try:
            (va, _), (vb, _) = await asyncio.gather(embedder.embed(a), embedder.embed(b))
            closeness, cheap = sum(x * y for x, y in zip(va, vb)), may_mean_the_same(a, b)
            verdict = await judge(a, b)
            hit = cheap and verdict and closeness >= 0.85
            result = "right" if hit == same else "WRONG ANSWER SERVED" if hit else "missed a shortcut"
            print(f"  {'hit' if same else 'miss':6}  {closeness:10.3f}  {'pass' if cheap else 'stop':11}  {'yes' if verdict else 'no':5}  "
                  f"{result:20} {a}  |  {b}")
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED  {str(e) or repr(e)}"[:200])
            break
    await embedder.aclose()


async def main() -> None:
    settings = get_settings()
    providers = build_providers(settings)
    print("providers with a key:", ", ".join(providers) or "none")
    await check_models(settings, providers)
    if providers:
        await check_cache(settings, providers)
    for provider in providers.values():
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
