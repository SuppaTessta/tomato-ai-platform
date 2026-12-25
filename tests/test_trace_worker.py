"""From the queue into the database: nothing lost, nothing twice, nothing stuck."""

import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import redis.asyncio as aioredis
from redis.exceptions import OutOfMemoryError

from tomato.db import apply_schema, create_pool
from tomato.gateway.trace import MAX_NOTE, STREAM, Trace, TraceSink
from tomato.workers import traces as worker
from tomato.workers.traces import TraceFiler


@pytest.fixture
async def desk():
    """An empty queue, a database, and a way to send traces like the gateway does."""
    redis = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await redis.flushdb()
    pool = await create_pool(os.environ["DATABASE_URL"])
    await apply_schema(pool)

    class Desk:
        def __init__(self):
            self.redis, self.pool, self.sent = redis, pool, []

        async def send(self, **facts):
            t = Trace()
            t.team = {"team_id": uuid.uuid4(), "team_name": "Test", "key_id": uuid.uuid4()}
            t.status = 200
            for k, v in facts.items():
                setattr(t, k, v)
            await TraceSink(redis).send(t)
            self.sent.append(t.id)
            return t

        async def filed(self):
            rows = await pool.fetch("SELECT * FROM traces WHERE id = ANY($1::uuid[])", self.sent)
            return {r["id"]: r for r in rows}

    d = Desk()
    yield d
    await pool.execute("DELETE FROM traces WHERE id = ANY($1::uuid[])", d.sent)
    await redis.aclose()
    await pool.close()


async def clerk(desk, name="clerk-1"):
    filer = TraceFiler(desk.redis, desk.pool, name)
    await filer.prepare()
    return filer


async def test_a_note_is_filed_and_removed_from_the_queue(desk):
    t = await desk.send(provider="mock-a", model="m", cost_inr=0.000342, prompt_tokens=12, completion_tokens=5,
                        latency_ms=12.34, overhead_ms=1.5, attempts=[{"provider": "mock-a", "model": "m", "ok": True}],
                        guardrails={"hidden": {"PHONE": 1}}, request={"messages": [{"role": "user", "content": "hi"}]})
    assert await (await clerk(desk)).run_once(10) == 1
    row = (await desk.filed())[t.id]
    assert float(row["cost_inr"]) == 0.000342 and row["prompt_tokens"] == 12 and row["fallback"] is False
    assert json.loads(row["guardrails"]) == {"hidden": {"PHONE": 1}}
    assert await desk.redis.xlen(STREAM) == 0


async def test_an_empty_queue_is_fine(desk):
    assert await (await clerk(desk)).run_once(10) == 0


async def test_preparing_twice_is_fine(desk):
    await clerk(desk)
    await clerk(desk)


async def test_a_crash_before_confirming_loses_nothing(desk, monkeypatch):
    await desk.send()
    first = await clerk(desk)
    monkeypatch.setattr(first, "_file", _crash)
    with pytest.raises(RuntimeError):
        await first.run_once(10)
    assert await desk.filed() == {}
    monkeypatch.setattr(worker, "TAKE_OVER_AFTER_MS", 0)          # don't wait half a minute in a test
    assert await (await clerk(desk, "clerk-2")).run_once(10) == 1
    assert len(await desk.filed()) == 1


async def _crash(notes):
    raise RuntimeError("power cut")


async def test_filing_the_same_note_twice_changes_nothing(desk, caplog):
    t = await desk.send(cost_inr=1.0)
    _, fields = (await desk.redis.xrange(STREAM))[0]
    filer = await clerk(desk)
    await filer.run_once(10)
    await desk.redis.xadd(STREAM, fields)
    assert await filer.run_once(10) == 1
    assert len(await desk.filed()) == 1 and float((await desk.filed())[t.id]["cost_inr"]) == 1.0
    assert not caplog.records                                  # and it isn't reported as a problem either


async def test_a_bad_note_does_not_block_the_good_ones(desk):
    await desk.send()
    await desk.redis.xadd(STREAM, {"trace": "not json"})
    await desk.redis.xadd(STREAM, {"nonsense": "1"})
    await desk.send(status=10**12)                                # doesn't fit into the column
    await desk.send()
    filer = await clerk(desk)
    assert await filer.run_once(10) == 5
    assert len(await desk.filed()) == 2 and await desk.redis.xlen(STREAM) == 0


async def test_strange_characters_and_long_texts_are_stored(desk):
    t = await desk.send(request={"messages": [{"role": "user", "content": "nul \x00 half \ud800 " + "x" * 9000}]},
                        response={"content": "नमस्ते"})
    await (await clerk(desk)).run_once(10)
    row = (await desk.filed())[t.id]
    text = json.loads(row["request"])["messages"][0]["content"]
    assert text.startswith("nul  half ? xxx") and text.endswith("more characters)")
    assert json.loads(row["response"]) == {"content": "नमस्ते"}


@pytest.mark.parametrize("letter, messages, kept", [("y", 3, 4_000), ("y", 40, 200), ("न", 10, 200), ("न", 40, None)])
async def test_no_note_is_bigger_than_20_kilobytes(desk, letter, messages, kept):
    """A flood of long conversations must not fill Redis, which also keeps the budgets. So texts are cut
    as far as needed, and at last left out. The numbers always stay. (A Hindi letter needs three bytes.)"""
    t = await desk.send(request={"messages": [{"content": letter * 5_000}] * messages}, cost_inr=2.5)
    _, fields = (await desk.redis.xrange(STREAM))[0]
    assert len(fields["trace"].encode()) <= MAX_NOTE
    await (await clerk(desk)).run_once(10)
    row = (await desk.filed())[t.id]
    request = json.loads(row["request"])
    assert float(row["cost_inr"]) == 2.5
    if kept:
        assert request["messages"][0]["content"] == f"{letter * kept}… ({5_000 - kept} more characters)"
    else:
        assert "left_out" in request


async def test_a_nearly_full_disk_is_left_alone(desk, monkeypatch, caplog):
    """Half a gigabyte is not much. If Postgres can't write any more, everything stops."""
    monkeypatch.setattr(worker, "KEEP_FREE_BYTES", 10**18)
    await desk.send()
    assert await (await clerk(desk)).run_once(10) == 1
    assert await desk.filed() == {} and await desk.redis.xlen(STREAM) == 0      # gone from the queue, too: Redis has little room
    assert "nearly full" in caplog.text


async def test_a_full_redis_gets_room_again(desk, monkeypatch):
    """Redis is full of notes and refuses to write anything new, but it still hands out notes. The clerk
    comes back from a break. If he began with something new, both would wait for each other for ever."""
    await clerk(desk)                                      # the group exists since last week
    await desk.send()

    async def full(*_, **__):
        raise OutOfMemoryError("command not allowed when used memory > 'maxmemory'")

    monkeypatch.setattr(desk.redis, "xgroup_create", full)
    assert await TraceFiler(desk.redis, desk.pool, "clerk-2").run_once(10) == 1
    assert len(await desk.filed()) == 1


async def test_the_first_clerk_ever_makes_his_own_group(desk):
    await desk.send()
    filer = TraceFiler(desk.redis, desk.pool, "clerk-1")
    assert [await filer.run_once(10) for _ in range(2)] == [0, 1]


async def test_only_the_newest_records_are_kept(desk):
    hour = timedelta(hours=1)
    old, new = await desk.send(created_at=datetime.now(UTC) + hour), await desk.send(created_at=datetime.now(UTC) + 2 * hour)
    filer = await clerk(desk)
    await filer.run_once(10)
    await filer.tidy_up(keep_days=60, keep_newest=1)       # everything else in this database is older than these two
    assert set(await desk.filed()) == {new.id} != {old.id}


async def test_two_clerks_share_the_work(desk):
    for _ in range(6):
        await desk.send()
    a, b = await clerk(desk, "a"), await clerk(desk, "b")
    worker_batch, worker.BATCH = worker.BATCH, 3
    try:
        assert (await a.run_once(10), await b.run_once(10), await a.run_once(10)) == (3, 3, 0)
    finally:
        worker.BATCH = worker_batch
    assert len(await desk.filed()) == 6
