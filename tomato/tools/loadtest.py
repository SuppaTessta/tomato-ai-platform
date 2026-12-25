"""The load test: how much time does the gateway itself add when many people stream at once?

  python -m tomato.tools.loadtest provider      a pretend AI company on port 9000
  python -m tomato.tools.loadtest run           50 streams at the same time, 1,000 in total

On a server with Docker (the live gateway is not touched, see loadtest.yml):

  docker compose -f docker-compose.yml -f deploy/loadtest.yml run --rm loadtest

HOW WE MEASURE. A real provider's own time (seconds, and never the same) would hide the few
milliseconds that we add. So a pretend one writes into its answer when the question arrived and
when each word was sent. All clocks are on the same machine, so we can add up exactly the two parts that
belong to the gateway, and leave out the provider's time:

  client sends ---> [gateway] ---> provider      the way in:  arrival at the provider - sending
  client reads <--- [gateway] <--- provider      the way out: reading a word - the provider sending it
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import time
from typing import Any

# How the pretend model behaves: every answer is a little different, like in real life.
FIRST_WORD_S, WORDS, PAUSE_S = (0.2, 0.8), (20, 60), (0.015, 0.035)


async def pretend_provider(scope, receive, send) -> None:
    """The smallest possible web app that speaks OpenAI's streaming format."""
    if scope["type"] != "http":
        return
    arrived, more = time.time(), True
    while more:
        more = (await receive()).get("more_body", False)
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})

    async def say(data: str, more_body: bool = True) -> None:
        await send({"type": "http.response.body", "body": f"data: {data}\n\n".encode(), "more_body": more_body})

    words, pause = random.randint(*WORDS), random.uniform(*PAUSE_S)
    await asyncio.sleep(random.uniform(*FIRST_WORD_S))
    for _ in range(words):
        text = json.dumps({"arrived": arrived, "sent": time.time()}) + " "
        await say(
            json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
                }
            )
        )
        await asyncio.sleep(pause)
    await say(
        json.dumps(
            {
                "id": "x",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )
    )
    await say(
        json.dumps(
            {
                "id": "x",
                "choices": [],
                "usage": {"prompt_tokens": 30, "completion_tokens": words, "total_tokens": 30 + words},
            }
        )
    )
    await say("[DONE]", more_body=False)


class Customer:
    """One open connection to the gateway. Written by hand, because a comfortable HTTP library needs
    about a millisecond per request itself, and with 50 at once we would measure our own queue."""

    def __init__(self, gateway: str, key: str):
        self.host, self.port = gateway.removeprefix("http://").rstrip("/").split(":")
        self.key = key
        self.reader: Any = None
        self.writer: Any = None

    async def ask(self, n: int) -> dict:
        """Asks one question and returns the gateway's share of the time, in milliseconds."""
        if self.writer is None:
            self.reader, self.writer = await asyncio.open_connection(self.host, int(self.port), limit=1 << 20)
        body = json.dumps(
            {
                "model": "auto",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "You help customers of a food app."},
                    {
                        "role": "user",
                        "content": f"Question {n} at {time.time()}: my biryani arrived cold, call me on 98765 43210",
                    },
                ],
            }
        ).encode()
        request = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: {self.host}\r\nAuthorization: Bearer {self.key}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        self.writer.write(request)
        sent = time.time()
        way_in: Any = None
        delays: list[float] = []
        status = int((await self.reader.readline()).split()[1])
        while True:
            line = await self.reader.readline()
            now = time.time()
            if status != 200 or not line or line.startswith(b'data: {"error"'):
                self.writer.close()  # this connection is of no use any more
                self.writer = None
                return {"error": f"{status} {line[:200]!r}"}
            if line == b"0\r\n":  # HTTP's way of saying "that was all"
                await self.reader.readline()
                return {
                    "first_word": way_in + delays[0],
                    "way_in": way_in,
                    "each_word": statistics.median(delays),
                    "words": len(delays),
                }
            if not line.startswith(b"data: {"):
                continue
            chunk = json.loads(line[6:])
            if chunk["choices"] and (text := chunk["choices"][0]["delta"].get("content")):
                stamp = json.loads(text)
                way_in = way_in if way_in is not None else (stamp["arrived"] - sent) * 1000
                delays.append((now - stamp["sent"]) * 1000)


def line(name: str, values: list[float]) -> str:
    ordered = sorted(values)

    def p(share: float) -> float:
        return ordered[min(len(ordered) - 1, int(share * len(ordered)))]

    return f"| {name} | {p(0.5):.1f} ms | {p(0.95):.1f} ms | {p(0.99):.1f} ms | {ordered[-1]:.1f} ms |"


async def run(gateway: str, streams: int, requests: int, burst: bool) -> None:
    from tomato.config import get_settings
    from tomato.db import apply_schema, create_pool
    from tomato.teams import service_key

    pool = await create_pool(get_settings().database_url)
    await apply_schema(pool)
    key = await service_key(pool, "Load test", budget_inr=1_000_000)
    await pool.close()

    customers = [Customer(gateway, key) for _ in range(streams)]
    await asyncio.gather(*(c.ask(-1) for c in customers))  # open all connections first; not counted
    waiting, results = iter(range(requests)), []

    async def shop(c: Customer, place: int) -> None:  # asks the next question as soon as the last is answered
        await asyncio.sleep(place / streams)  # they don't all walk in at the same moment
        for n in waiting:
            results.append(await c.ask(n))

    started = time.perf_counter()
    if burst:  # the worst case: all press "send" in the same instant
        for first in range(0, requests, streams):
            results += await asyncio.gather(*(c.ask(first + i) for i, c in enumerate(customers)))
    else:
        await asyncio.gather(*(shop(c, i) for i, c in enumerate(customers)))
    took = time.perf_counter() - started

    good, bad = [r for r in results if "error" not in r], [r["error"] for r in results if "error" in r]
    print(
        f"\n{len(results)} streams, {streams} at the same time{', all starting in the same instant' if burst else ''}. {len(bad)} errors. "
        f"{took:.1f} s, {len(good) / took:.0f} streams and {sum(r['words'] for r in good) / took:.0f} words per second.\n"
    )
    if bad:
        print("first errors:", bad[:3])
    if good:
        print("| Added by the gateway | p50 | p95 | p99 | worst |\n|---|---|---|---|---|")
        print(line("until the first word (way in + way out)", [r["first_word"] for r in good]))
        print(line("only the way in (login, limits, black marker, cache, routing)", [r["way_in"] for r in good]))
        print(line("to each later word", [r["each_word"] for r in good]))


def main() -> None:
    args = argparse.ArgumentParser(description="Load test for the gateway")
    args.add_argument("what", choices=["provider", "run"])
    args.add_argument("--gateway", default=os.getenv("GATEWAY_URL", "http://localhost:8000"))
    args.add_argument("--streams", type=int, default=50)
    args.add_argument("--requests", type=int, default=1000)
    args.add_argument("--burst", action="store_true", help="all streams start in the same instant")
    wish = args.parse_args()
    if wish.what == "provider":
        import uvicorn

        # On all addresses, because the gateway sits in another container.
        uvicorn.run("tomato.tools.loadtest:pretend_provider", host="0.0.0.0", port=9000, log_level="warning")  # noqa: S104
    else:
        asyncio.run(run(wish.gateway, wish.streams, wish.requests, wish.burst))


if __name__ == "__main__":
    main()
