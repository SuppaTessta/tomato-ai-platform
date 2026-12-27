"""Shadow tests: a new cook gets copies of real orders. The guests must never notice, and the report must be true."""

import asyncio
import dataclasses
import json
import os
import time
import uuid

import httpx
import pytest
import redis.asyncio as aioredis
from fastapi import Request

from tomato.control.app import app as control_app
from tomato.control.shadows import conclusion
from tomato.gateway import shadow
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.gateway.chat import ChatCall
from tomato.providers.base import error_from_status
from tomato.teams import announce_change, service_key
from tomato.workers import shadows as worker
from tomato.workers.shadows import ShadowClerk, choose_judge
from tomato.workers.traces import TraceFiler

from .test_bill import body_of
from .test_mcp import use
from .test_roles import ADMIN, VIEWER, call, person, visitors  # noqa: F401

TODAY, CANDIDATE, JUDGE = "mock-a/mock-a-model", "mock-b/mock-b-model", "mock-b/mock-b-pro"
MENU = {TODAY: 1, CANDIDATE: 2, JUDGE: 5}


def verdict(word, reason="They say the same."):
    """What a judge answers."""
    return json.dumps({"reason": reason, "verdict": word})


class Restaurant:
    """A team whose customers ask, a clerk, and models that say what the test tells them to."""

    def __init__(self, call, redis, http):  # noqa: F811
        self.call, self.redis, self.http = call, redis, http
        self.says = {TODAY: "On its way.", CANDIDATE: "It comes soon.", JUDGE: verdict("SAME")}  # or a list
        self.takes_s = {TODAY: 0.0, CANDIDATE: 0.0, JUDGE: 0.0}
        self.finish = "stop"
        self.asked = []  # what the companies were asked: (model, request)

    async def model(self, company, body):
        """Stands in for a company. Every answer has 100 tokens in and 10 out."""
        name = f"{company}/{body['model']}"
        self.asked.append((name, body))
        await asyncio.sleep(self.takes_s[name])
        said = self.says[name].pop(0) if isinstance(self.says[name], list) else self.says[name]
        if isinstance(said, int):
            raise error_from_status(company, said, "simulated")
        message = said if isinstance(said, dict) else {"role": "assistant", "content": said}
        return {
            "id": "x",
            "object": "chat.completion",
            "created": 1,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if "tool_calls" in message else self.finish,
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        }

    async def new_team(self, who=ADMIN):
        made = (await self.call(who, "POST", "/teams", name=f"Shop {uuid.uuid4().hex[:8]}", budget_inr=5)).json()
        return made["team"]["id"], person(made["api_key"])

    async def start(self, expect=201, who=ADMIN, **wish):
        r = await self.call(who, "POST", "/shadows", **{"team_id": self.team_id, "model": CANDIDATE, **wish})
        assert r.status_code == expect, r.text
        return r.json()

    async def order(self, text="Where is my food?", headers=None, key=None, **more):
        """A customer asks. Afterwards the gateway has finished its paperwork, too."""
        r = await self.http.post(
            "/v1/chat/completions",
            headers={**(key or self.key), **(headers or {})},
            json={"messages": [{"role": "user", "content": text}], **more},
        )
        await all_done(gateway_app.state.background)
        return r

    async def copies(self):
        return [json.loads(fields["copy"]) for _, fields in await self.redis.xrange(shadow.STREAM)]

    async def clerk(self, name="clerk-1"):
        clerk = ShadowClerk(self.redis, control_app.state.pool, self.service, MENU, name, pauses_s=(0, 0))
        await clerk.prepare()
        return clerk

    async def report(self, test, who=ADMIN, query=""):
        """The clerk empties the tray, and we look at the page."""
        clerk = await self.clerk()
        while await clerk.run_once(10):
            pass
        await all_done(gateway_app.state.background)
        return (await self.call(who, "GET", f"/shadows/{test['id']}{query}")).json()


@pytest.fixture
async def shop(gateway, call, monkeypatch):  # noqa: F811
    redis = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    here = Restaurant(call, redis, gateway)
    for company in ("mock-a", "mock-b"):
        monkeypatch.setattr(
            gateway_app.state.providers[company], "chat", lambda body, company=company: here.model(company, body)
        )
    here.team_id, here.key = await here.new_team()
    pool = control_app.state.pool
    key = await service_key(pool, "Shadow tests", budget_inr=100)
    await pool.execute("UPDATE teams SET budget_inr = 100 WHERE name = 'Shadow tests'")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app), base_url="http://gateway", headers=person(key)
    ) as service:
        here.service = service
        yield here
    await redis.aclose()


# ---------- the customer never notices ----------


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("trouble", ["slow", "broken"])
async def test_a_customer_never_waits_for_a_copy(shop, monkeypatch, caplog, stream, trouble):
    redis, put = gateway_app.state.redis, gateway_app.state.redis.xadd

    async def bad_tray(name, *args, **more):
        if name == shadow.STREAM:
            await asyncio.sleep(0.5)
            if trouble == "broken":
                raise ConnectionError("Redis is away")
        return await put(name, *args, **more)

    monkeypatch.setattr(redis, "xadd", bad_tray)
    await shop.start()
    started = time.perf_counter()
    r = await shop.http.post(
        "/v1/chat/completions",
        headers=shop.key,
        json={"stream": stream, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200 and time.perf_counter() - started < 0.4
    await all_done(gateway_app.state.background)
    assert len(await shop.copies()) == (trouble == "slow") and ("a copy was lost" in caplog.text) == (
        trouble == "broken"
    )


async def test_if_nobody_empties_the_tray_the_oldest_copies_go(shop, monkeypatch):
    monkeypatch.setattr(shadow, "MAX_WAITING", 3)
    await shop.start()
    for i in range(5):
        assert (await shop.order(f"question {i}")).status_code == 200
    assert [c["body"]["messages"][0]["content"] for c in await shop.copies()] == [
        "question 2",
        "question 3",
        "question 4",
    ]


# ---------- which requests are copied ----------


async def test_only_fresh_and_good_answers_are_copied(shop):
    gateway_app.state.settings = dataclasses.replace(gateway_app.state.settings, cache_enabled=True)
    await shop.order("before the test")
    test = await shop.start()
    assert (await shop.copies()) == []

    async def copied(*args, status=200, **more):
        before = len(await shop.copies())
        assert (await shop.order(*args, **more)).status_code == status
        return len(await shop.copies()) > before

    assert await copied("a question") and await copied("a stream", stream=True)
    assert not await copied("a question")  # this time the answer came from the cache
    assert not await copied("chaos", headers={"X-Tomato-Chaos": "fail-provider=mock-b"})
    assert not await copied(
        [
            {"type": "text", "text": "What is this?"},
            {"type": "image_url", "image_url": {"url": "https://x.example/y.png"}},
        ]
    )
    assert not await copied("another team", key=(await shop.new_team())[1])
    assert not await copied("no such route", headers={"X-Tomato-Route": "nowhere"}, status=400)
    assert not await copied("far too long " * 5_000)
    shop.finish = "length"
    assert not await copied("tell me everything")  # cut off in the middle of a sentence
    shop.finish, shop.says = "stop", {TODAY: 500, CANDIDATE: 500, JUDGE: 500}
    assert not await copied("nobody answers", status=503)
    shop.says = {TODAY: "Fine.", CANDIDATE: "Fine.", JUDGE: "Fine."}
    assert (await shop.call(ADMIN, "POST", f"/shadows/{test['id']}/stop")).json()["status"] == "stopped"
    assert not await copied("after the test")


async def test_a_customer_who_hangs_up_is_not_copied(shop):
    await shop.start()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"authorization", shop.key["Authorization"].encode())],
            "app": gateway_app,
        },
        receive=body_of({"stream": True, "messages": [{"role": "user", "content": "one two three four five"}]}),
    )
    pieces = (await ChatCall(request).run()).body_iterator
    await anext(pieces)
    await pieces.aclose()
    await all_done(gateway_app.state.background)
    assert await shop.copies() == []


async def test_the_dice_decide_which_share_is_copied(shop, monkeypatch):
    await shop.start(percent=30)
    for dice, copies in ((0.299, 1), (0.300, 1), (0.999, 1), (0.0, 2)):
        monkeypatch.setattr(shadow.random, "random", lambda dice=dice: dice)
        await shop.order()
        assert len(await shop.copies()) == copies
    for share in (0, 101):
        await shop.start(percent=share, expect=422)


async def test_personal_details_reach_nobody(shop):
    shop.says |= {TODAY: "We will ring 98765 43210.", CANDIDATE: "Call Ravi on 91234 56789."}
    test = await shop.start()
    await shop.order("My number is 98765 43210 and my mail is asha@example.com")
    copies, report = await shop.copies(), await shop.report(test)
    assert report["results"][0]["question"] == "My number is [PHONE_1] and my mail is [EMAIL_1]"
    assert report["results"][0]["candidate_answer"] == "Call Ravi on [PHONE_1]."  # a number that the model made up
    everything = json.dumps([copies, shop.asked, report])
    assert not any(secret in everything for secret in ("43210", "asha@", "56789"))


# ---------- the clerk ----------


async def test_a_pair_from_the_order_to_the_report(shop):
    shop.takes_s = {TODAY: 0.05, CANDIDATE: 0.15, JUDGE: 0.0}
    test = await shop.start()
    order = await shop.order("Where is my food?", temperature=0.5, max_tokens=50, stream_options=None)
    report = await shop.report(test)
    (pair,) = report["results"]
    assert (pair["question"], pair["live_answer"], pair["candidate_answer"]) == (
        "Where is my food?",
        "On its way.",
        "It comes soon.",
    )
    assert (pair["verdict"], pair["live_model"]) == ("same", TODAY)
    assert pair["why"] == f"They say the same. (Judge: {JUDGE})"
    # 100 tokens in and 10 out, with the prices in catalog.py and 100 rupees per dollar
    assert (pair["live_cost_inr"], pair["candidate_cost_inr"]) == (0.0014, 0.0028)
    assert 50 <= pair["live_latency_ms"] < 140 and 150 <= pair["candidate_latency_ms"] < 300
    assert (report["status"], report["pairs"], report["verdicts"]["same"]) == ("running", 1, 1)

    # The candidate got exactly the request that today's model got.
    (_, first), (model, second), (judge, question) = shop.asked
    assert (model, judge) == (CANDIDATE, JUDGE) and {**first, "model": ""} == {**second, "model": ""}
    assert "Where is my food?" in question["messages"][1]["content"]

    # Both extra calls have traces, and our own team pays for them.
    traces = {t["id"]: t for t in (json.loads(f["trace"]) for _, f in await shop.redis.xrange("traces"))}
    assert (
        traces[pair["trace_id"]]["team_id"] == shop.team_id and pair["trace_id"] == order.headers["x-tomato-trace-id"]
    )
    assert traces[pair["candidate_trace_id"]]["team_name"] == "Shadow tests"
    assert [t["session_id"] for t in traces.values()].count(f"shadow-{test['id']}") == 2
    assert (await shop.http.get("/v1/usage", headers=shop.key)).json()["requests"] == 1


async def test_a_streamed_answer_counts_from_the_first_to_the_last_word(shop):
    test = await shop.start()
    await shop.order("one two three [mock-a:drip=30]", stream=True, stream_options={"include_usage": True})
    (pair,) = (await shop.report(test))["results"]
    assert pair["live_answer"].strip() == "[mock-a] You said: one two three [mock-a:drip=30]"
    assert pair["live_latency_ms"] >= 7 * 30 and pair["live_cost_inr"] > 0


async def test_tool_calls_are_compared_but_nobody_carries_them_out(shop):
    def refund(arguments):  # some companies leave out "content"
        return {
            "role": "assistant",
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "refund", "arguments": arguments}}],
        }

    shop.says |= {TODAY: refund('{"order": "TMT-1", "inr": 90}'), CANDIDATE: refund('{"order":"TMT-1","inr":90}')}
    test = await shop.start()
    tool = {"type": "function", "function": {"name": "refund", "parameters": {"type": "object", "properties": {}}}}
    await shop.order("It was cold!", tools=[tool])
    (pair,) = (await shop.report(test))["results"]
    assert (pair["live_answer"], pair["verdict"]) == ('refund({"order": "TMT-1", "inr": 90})', "same")
    assert [body.get("tools") for _, body in shop.asked] == [
        [tool],
        [tool],
    ]  # one question to each of them, and that was all


async def test_our_own_checks_do_not_make_todays_model_look_slow_or_expensive(shop):
    """The topic check asks a small model first. The candidate doesn't have to wait or pay for that."""
    await shop.call(ADMIN, "PATCH", f"/teams/{shop.team_id}", blocked_topics=["politics"])
    shop.says[TODAY], shop.takes_s[TODAY] = "0", 0.1
    test = await shop.start()
    await shop.order()
    assert len(shop.asked) == 2  # the topic check, and the answer
    (pair,) = (await shop.report(test))["results"]
    assert 100 <= pair["live_latency_ms"] < 180 and pair["live_cost_inr"] == 0.0014


@pytest.mark.parametrize(
    "said, first_better, second_better",
    [
        (verdict("A"), "live", "candidate"),
        (verdict("B"), "candidate", "live"),
        (verdict("SAME"), "same", "same"),
        ("Both answers are reasonable. The system prompt asks for", "unclear", "unclear"),  # a real judge, 26 Dec
        ("", "unclear", "unclear"),
    ],
)
async def test_the_judge_does_not_know_whose_answer_is_whose(shop, monkeypatch, said, first_better, second_better):
    shop.says[JUDGE] = said
    test = await shop.start()
    for order, better in ((["live", "candidate"], first_better), (["candidate", "live"], second_better)):
        monkeypatch.setattr(worker.random, "sample", lambda *_, order=order: order)
        await shop.order()
        assert (await shop.report(test))["results"][0]["verdict"] == better
        material = next(body for model, body in reversed(shop.asked) if model == JUDGE)["messages"][1]["content"]
        a, b = [shop.says[{"live": TODAY, "candidate": CANDIDATE}[side]] for side in order]
        assert f"<answer_a>\n{a}\n</answer_a>\n<answer_b>\n{b}\n</answer_b>" in material


async def test_the_reader_learns_who_is_who(shop, monkeypatch):
    """The judge speaks of A and B, because it must not know more. The report must not."""
    shop.says[JUDGE] = verdict("A", "Answer A is kinder, but answer B can answer a question.")
    test = await shop.start()
    monkeypatch.setattr(worker.random, "sample", lambda *_: ["candidate", "live"])
    await shop.order()
    assert (await shop.report(test))["results"][0]["why"].startswith(
        "The candidate's answer is kinder, but today's answer can answer a question. (Judge: "
    )


async def test_without_a_judge_there_is_no_verdict(shop):
    shop.says[JUDGE] = 429  # busy, and stays busy
    test = await shop.start()
    await shop.order()
    (pair,) = (await shop.report(test))["results"]
    assert pair["verdict"] == "unclear" and JUDGE in pair["why"] and pair["candidate_answer"] == "It comes soon."


async def test_the_same_words_need_no_judge(shop):
    shop.says[CANDIDATE] = "on its\n way."
    test = await shop.start()
    await shop.order()
    assert (await shop.report(test))["results"][0]["why"] == "the same words"
    assert JUDGE not in [model for model, _ in shop.asked]


def test_no_model_judges_its_own_work():
    assert choose_judge(MENU, {TODAY, CANDIDATE}) == JUDGE
    assert choose_judge(MENU, {TODAY, JUDGE}) == CANDIDATE
    assert choose_judge({TODAY: 1, CANDIDATE: 2}, {TODAY, CANDIDATE}) == CANDIDATE  # nobody else is there


async def test_a_model_is_not_compared_with_itself(shop):
    """A team that wants the fastest model gets another one from time to time, and sometimes it is the candidate."""
    test = await shop.start()
    await shop.order(model=CANDIDATE)
    asked = len(shop.asked)
    assert (await shop.report(test))["pairs"] == 0 and len(shop.asked) == asked  # and nobody pays for it
    await shop.order()
    report = await shop.report(test)
    assert report["pairs"] == 1 and report["live"]["models"] == [TODAY]


async def test_a_team_that_uses_only_the_candidate_can_not_be_tested(shop):
    """Such a test would wait for its first pair for ever."""
    filer = TraceFiler(shop.redis, control_app.state.pool, "test")
    await filer.prepare()
    await shop.order()
    await shop.order(headers={"X-Tomato-Chaos": "fail-provider=mock-a,mock-b"})  # nobody's answer
    await filer.run_once(10)
    assert "already" in (await shop.start(model=TODAY, expect=422))["detail"]
    await shop.order(model=CANDIDATE)
    await filer.run_once(10)
    await shop.start(model=TODAY)  # now there is something to compare


async def test_the_answer_of_a_stand_in_does_not_count(shop):
    """The gateway's fallback helps customers. Here it would praise or blame the wrong model."""
    shop.says[CANDIDATE] = 429
    test = await shop.start()
    await shop.order()
    report = await shop.report(test)
    (pair,) = report["results"]
    assert pair["verdict"] == "no_answer" and "mock-a" in pair["why"] and pair["candidate_latency_ms"] is None
    assert report["candidate"]["no_answer_share"] == 1 and "no answer to 1 of 1" in report["conclusion"]
    assert report["live"]["no_answer_share"] is None and report["live"]["p50_ms"] is None


async def test_a_candidate_that_was_busy_for_a_moment_gets_another_chance(shop):
    shop.says[CANDIDATE] = [529, 529, "It comes soon."]  # the gateway tries twice, then somebody else answers
    test = await shop.start()
    await shop.order()
    (pair,) = (await shop.report(test))["results"]
    assert (pair["verdict"], pair["candidate_answer"]) == ("same", "It comes soon.")


async def test_broken_json_is_a_worse_answer(shop):
    shop.says |= {TODAY: '{"minutes": 5}', CANDIDATE: "five minutes"}
    test = await shop.start()
    await shop.order(response_format={"type": "json_object"})
    (pair,) = (await shop.report(test))["results"]
    assert pair["verdict"] == "live" and "invalid_json_output" in pair["why"]


async def test_an_empty_budget_of_ours_is_not_the_candidates_fault(shop):
    await control_app.state.pool.execute("UPDATE teams SET budget_inr = 0 WHERE name = 'Shadow tests'")
    await announce_change(shop.redis)
    test = await shop.start()
    await shop.order()
    report = await shop.report(test)
    assert (report["status"], report["pairs"]) == ("stopped", 0) and "budget" in report["why"]
    await shop.order()
    assert await shop.copies() == []


async def test_a_revoked_key_of_ours_is_not_the_candidates_fault(shop, monkeypatch):
    test = await shop.start()
    await shop.order()
    await control_app.state.pool.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE team_id = (SELECT id FROM teams WHERE name = 'Shadow tests')"
    )
    clerk = await shop.clerk()
    with pytest.raises(ExceptionGroup, match="unhandled"):
        await clerk.run_once(10)
    monkeypatch.setattr(worker, "TAKE_OVER_AFTER_MS", 0)
    shop.service.headers.update(
        person(await service_key(control_app.state.pool, "Shadow tests", budget_inr=100))
    )  # what work() does
    report = await shop.report(test)
    assert (report["status"], report["pairs"], report["verdicts"]["same"]) == ("running", 1, 1)


async def test_a_test_ends_by_itself(shop):
    test = await shop.start(pairs=3)  # the clerk works on two copies side by side
    for i in range(5):
        await shop.order(f"question {i}")
    report = await shop.report(test)
    assert (report["status"], report["pairs"], len(report["results"])) == ("done", 3, 3) and report["ended_at"]
    asked = len(shop.asked)
    await shop.order("after the test")
    assert await shop.copies() == [] and len(shop.asked) == asked + 1


async def test_a_crash_loses_nothing_and_doubles_nothing(shop, monkeypatch):
    test = await shop.start()
    for i in range(3):
        await shop.order(f"question {i}")

    async def power_cut(*_):
        raise RuntimeError("power cut")

    monkeypatch.setattr(worker, "TAKE_OVER_AFTER_MS", 0)  # don't wait five minutes in a test
    for moment in ("compare", "_file", "confirm"):  # before asking, after asking, after filing
        clerk = await shop.clerk(moment)
        monkeypatch.setattr(clerk, moment, power_cut)
        with pytest.raises(ExceptionGroup):
            await clerk.run_once(10)
    filed = await control_app.state.pool.fetchval(
        "SELECT count(*) FROM shadow_results WHERE test_id = $1::uuid", test["id"]
    )
    asked = [model for model, _ in shop.asked].count(CANDIDATE)
    assert filed > 0
    report = await shop.report(test)
    assert sorted(p["question"] for p in report["results"]) == ["question 0", "question 1", "question 2"]
    assert [model for model, _ in shop.asked].count(CANDIDATE) == asked + 3 - filed  # what was filed is not asked again
    assert await shop.redis.xlen(shadow.STREAM) == 0


async def test_a_useless_note_does_not_block_the_good_ones(shop):
    test = await shop.start()
    for note in ({"copy": "not json"}, {"nonsense": "1"}, {"copy": '{"test_id": "x"}'}):
        await shop.redis.xadd(shadow.STREAM, note)
    await shop.order()
    assert (await shop.report(test))["pairs"] == 1 and await shop.redis.xlen(shadow.STREAM) == 0


@pytest.mark.parametrize("moment", ["before", "during"])
async def test_the_team_is_deleted_in_the_middle(shop, moment):
    test = await shop.start()
    await shop.order()
    if moment == "before":
        await shop.call(ADMIN, "DELETE", f"/teams/{shop.team_id}")
    else:
        answer = shop.model

        async def model(company, body):
            await shop.call(ADMIN, "DELETE", f"/teams/{shop.team_id}")
            return await answer(company, body)

        shop.model = model
    assert (await shop.report(test))["detail"] == "No such shadow test."
    assert await shop.redis.xlen(shadow.STREAM) == 0


async def test_copies_are_never_copied_again(shop):
    test = await shop.start()
    await shop.order()
    await shop.report(test)
    assert await shop.copies() == []  # neither the candidate's call nor the judge's
    ours = await control_app.state.pool.fetchval("SELECT id::text FROM teams WHERE name = 'Shadow tests'")
    assert "can't be tested itself" in (await shop.start(team_id=ours, expect=422))["detail"]


# ---------- the control room ----------


async def test_one_running_test_per_team(shop):
    test = await shop.start()
    assert "already has a running" in (await shop.start(expect=409))["detail"]
    await shop.start(team_id=(await shop.new_team())[0])  # another team may
    await shop.call(ADMIN, "POST", f"/shadows/{test['id']}/stop")
    await shop.start()


async def test_impossible_wishes_are_refused(shop):
    for wish in ({"model": "nobody/nothing"}, {"model": "auto"}, {"pairs": 0}, {"pairs": 501}, {"speed": 5}):
        assert (await shop.start(**wish, expect=422))["detail"]
    await shop.start(team_id=str(uuid.uuid4()), expect=404)
    assert (await shop.call(ADMIN, "GET", f"/shadows/{uuid.uuid4()}")).status_code == 404


async def test_visitors_may_only_test_what_is_theirs(shop, visitors):  # noqa: F811
    me, somebody_else = visitors
    my_team, _ = await shop.new_team(me)
    test = await shop.start(team_id=my_team, who=me)
    assert test["locked"] is False and test["owner"] == (await shop.call(me, "GET", "/me")).json()["team"]
    platform = await control_app.state.pool.fetchval("SELECT id::text FROM teams WHERE name = 'Shadow tests'")
    for who, team in (
        (somebody_else, my_team),
        (me, shop.team_id),
        (me, platform),
        (VIEWER, shop.team_id),
        (shop.key, shop.team_id),
    ):
        await shop.start(team_id=team, who=who, expect=403)
    assert (await shop.call(somebody_else, "GET", f"/shadows/{test['id']}")).json()["locked"] is True
    mine = f"/shadows/{test['id']}"
    assert (await shop.call(me, "DELETE", mine)).status_code == 409  # still running
    assert (await shop.call(me, "POST", f"{mine}/stop")).json()["status"] == "stopped"
    assert (await shop.call(somebody_else, "DELETE", mine)).status_code == 403
    assert [(await shop.call(me, how, mine)).status_code for how in ("DELETE", "GET")] == [200, 404]
    for _ in range(9):
        await shop.start(team_id=(await shop.new_team(me))[0], who=me)
    await shop.start(team_id=(await shop.new_team(me))[0], who=me, expect=429)  # ten per hour


async def test_the_list_is_not_full_of_what_strangers_try(shop, visitors):  # noqa: F811
    me, somebody_else = visitors
    ours, mine = await shop.start(), await shop.start(team_id=(await shop.new_team(me))[0], who=me)
    for who, query, sees_mine in (
        (me, "", True),
        (somebody_else, "", False),
        (ADMIN, "", False),
        (ADMIN, "?strangers=true", True),
    ):
        seen = {t["id"] for t in (await shop.call(who, "GET", f"/shadows{query}")).json()["tests"]}
        assert ours["id"] in seen and (mine["id"] in seen) is sees_mine
    assert (
        await shop.call(somebody_else, "GET", f"/shadows/{mine['id']}")
    ).status_code == 200  # who has the link may look


async def test_people_of_a_team_see_only_their_own_tests(shop):
    ours, theirs = await shop.start(), await shop.start(team_id=(await shop.new_team())[0])
    assert [t["id"] for t in (await shop.call(shop.key, "GET", "/shadows")).json()["tests"]] == [ours["id"]]
    assert (await shop.call(shop.key, "GET", f"/shadows/{ours['id']}")).status_code == 200
    assert (await shop.call(shop.key, "GET", f"/shadows/{theirs['id']}")).status_code == 404
    assert {ours["id"], theirs["id"]} <= {t["id"] for t in (await shop.call(ADMIN, "GET", "/shadows")).json()["tests"]}


async def test_visitors_can_not_read_what_other_teams_said(shop, visitors, control):  # noqa: F811
    me, somebody_else = visitors
    shop.team_id, shop.key = await shop.new_team(me)
    shop.says[CANDIDATE] = "our secret recipe"
    test = await shop.start(who=me)
    await shop.order("our secret recipe")
    for who, readable in ((me, True), (ADMIN, True), (VIEWER, True), (shop.key, True), (somebody_else, False)):
        report = await shop.report(test, who)
        assert (
            report["texts_hidden"] is not readable
            and report["pairs"] == 1
            and ("secret" in json.dumps(report)) is readable
        )

    # The candidate's and the judge's requests repeat these texts. They are traces of the team "Shadow tests".
    filer = TraceFiler(shop.redis, control_app.state.pool, "test")
    await filer.prepare()
    await filer.run_once(10)
    copies = (await shop.call(somebody_else, "GET", f"/traces?session=shadow-{test['id']}")).json()["traces"]
    assert len(copies) == 2 and "secret" not in json.dumps(copies)  # the list has a column with the question
    for trace in copies:
        assert "secret" in (await shop.call(me, "GET", f"/traces/{trace['id']}")).text
        assert "secret" not in (await shop.call(somebody_else, "GET", f"/traces/{trace['id']}")).text
    await shop.call(ADMIN, "DELETE", f"/teams/{shop.team_id}")  # and then?
    for trace in copies:
        assert "secret" not in (await shop.call(somebody_else, "GET", f"/traces/{trace['id']}")).text
        assert "secret" in (await shop.call(ADMIN, "GET", f"/traces/{trace['id']}")).text


@pytest.fixture
async def finished(shop):
    """A test with numbers that we can work out by hand: 100, 200 ... 2000 ms and one request without an answer."""
    test = await shop.start()
    for i in range(1, 22):
        verdict = {21: "no_answer", 20: "unclear", 19: "live", 18: "live", 17: "candidate"}.get(i, "same")
        await control_app.state.pool.execute(
            """INSERT INTO shadow_results VALUES ($1::uuid, gen_random_uuid(), now(), $2, $3, 'x', $4, 0.004, 'y', $5, $6, NULL, $7, '')""",
            test["id"],
            f"question {i}",
            TODAY,
            i * 100,
            *((None, None) if i == 21 else (i * 50, 0.001)),
            verdict,
        )
    return test


async def test_old_reports_go_together_with_old_traces(shop):
    old, running = await shop.start(), await shop.start(team_id=(await shop.new_team())[0])
    pool = control_app.state.pool
    await pool.execute(
        "UPDATE shadow_tests SET status = 'done', ended_at = now() - interval '61 days' WHERE id = $1::uuid", old["id"]
    )
    await pool.execute(
        "UPDATE shadow_tests SET created_at = now() - interval '99 days' WHERE id = $1::uuid", running["id"]
    )
    await TraceFiler(shop.redis, pool, "test").tidy_up(keep_days=60)
    assert [(await shop.call(ADMIN, "GET", f"/shadows/{t['id']}")).status_code for t in (old, running)] == [404, 200]


async def test_the_numbers_of_a_report(shop, finished):
    report = await shop.report(finished)
    # The 21st question took today's model 2.1 s, but the candidate gave no answer. So it is left out on both sides.
    assert report["live"] == {
        "models": [TODAY],
        "p50_ms": 1050,
        "p95_ms": 1905,
        "cost_of_1000_inr": 4,
        "no_answer_share": None,
    }
    assert report["candidate"] == {
        "models": [CANDIDATE],
        "p50_ms": 525,
        "p95_ms": 952.5,
        "cost_of_1000_inr": 1,
        "no_answer_share": 1 / 21,
    }
    assert report["verdicts"] == {"same": 16, "candidate": 1, "live": 2, "unclear": 1, "no_answer": 1}
    assert report["conclusion"].startswith("Judged pairs so far: 19. That is too little to decide")
    await control_app.state.pool.execute(
        "UPDATE shadow_results SET verdict = 'same' WHERE test_id = $1::uuid AND verdict = 'unclear'", finished["id"]
    )
    assert (await shop.report(finished))["conclusion"] == (
        "No clear difference. The candidate won 1 pair, today's answers won 2, and 17 were equally good. "
        "By luck, that happens in 100 of 100 tests. The candidate gave no answer to 1 of 21 requests. "
        "mock-b-model would cost 75% less and answer 0.5 s sooner."
    )
    assert [p["question"] for p in (await shop.report(finished, query="?verdict=live"))["results"]] == [
        "question 19",
        "question 18",
    ]
    assert (await shop.call(ADMIN, "GET", f"/shadows/{finished['id']}?verdict=perfect")).status_code == 422


async def test_a_few_expensive_answers_can_not_hide_in_the_average(shop, finished):
    """The first long test on the live server said "43% less". Two answers of an expensive model had made 59% of the bill."""
    report = await shop.report(finished)
    (only,) = report["by_model"]
    assert report["questions"] == 21
    assert only == {"model": TODAY, "answers": 20, "cost_of_1000_inr": 4, "share_of_cost": 1, "p50_ms": 1050}
    await control_app.state.pool.execute(
        """UPDATE shadow_results SET live_model = $2, live_cost_inr = 0.076 WHERE test_id = $1::uuid AND question = 'question 1'""",
        finished["id"],
        JUDGE,
    )
    usual, expensive = (await shop.report(finished))["by_model"]
    assert (usual["model"], usual["answers"], usual["share_of_cost"]) == (TODAY, 19, 0.5)
    assert (expensive["model"], expensive["answers"], expensive["share_of_cost"], expensive["cost_of_1000_inr"]) == (
        JUDGE,
        1,
        0.5,
        76,
    )


async def test_assistants_can_ask_for_the_report(shop, finished, control):
    team = (await shop.call(ADMIN, "GET", f"/teams/{shop.team_id}")).json()["name"]
    (report,) = (await use(control, "shadow_report", team=team.lower()))["tests"]
    assert (
        report["verdicts"]["same"] == 16
        and "too little to decide" in report["conclusion"]
        and report["candidate"]["p50_ms"] == 525
    )
    assert "question" not in json.dumps(report) and finished["id"] not in json.dumps(
        await use(control, "shadow_report", team="nobody")
    )


@pytest.mark.parametrize(
    "won, lost, words",
    [
        (
            2,
            13,
            "Today's answers are better. The candidate won 2 pairs, today's answers won 13, and 7 were equally good. "
            "By luck, that happens in less than 1 of 100 tests.",
        ),
        (
            13,
            4,
            "The candidate's answers are better. The candidate won 13 pairs, today's answers won 4, and 7 were equally good. "
            "By luck, that happens in 5 of 100 tests.",
        ),
        (  # a real test, 27 Dec
            14,
            5,
            "The candidate's answers look better, but it can still be luck. The candidate won 14 pairs, today's answers won 5, "
            "and 7 were equally good. By luck, that happens in 6 of 100 tests.",
        ),
        (
            5,
            14,
            "Today's answers look better, but it can still be luck. The candidate won 5 pairs, today's answers won 14,",
        ),
        (
            9,
            4,
            "No clear difference. The candidate won 9 pairs, today's answers won 4, and 7 were equally good. "
            "By luck, that happens in 27 of 100 tests.",
        ),
        (
            0,
            13,
            "Today's answers are better. The candidate won no pair, today's answers won 13, and 7 were equally good.",
        ),
    ],
)
def test_the_first_sentence_says_who_is_better(won, lost, words):
    """The same rule as in the comparisons of prompts: a difference that a coin shows, too, is no difference."""
    side = {"p50_ms": 1000, "cost_of_1000_inr": 4}
    verdicts = {"same": 7, "candidate": won, "live": lost, "unclear": 2, "no_answer": 0}
    assert conclusion("company/new-cook", side, side, verdicts).startswith(words)


@pytest.mark.parametrize(
    "questions, words",
    [
        (6, "These pairs come from only 6 different questions, so they say little about others."),
        (1, "These pairs come from only 1 question, so they say little about others."),
        (20, None),
        (None, None),  # the team doesn't let us keep texts, so nobody knows
    ],
)
def test_the_same_question_again_is_not_a_new_coin(questions, words):
    """24 pairs looked like a lot, on 27 December. But they were 6 questions, asked again and again."""
    side = {"p50_ms": 1000, "cost_of_1000_inr": 4}
    verdicts = {"same": 7, "candidate": 13, "live": 4, "unclear": 0, "no_answer": 0}
    text = conclusion("company/new-cook", side, side, verdicts, questions)
    assert (words in text) if words else ("These pairs" not in text)


@pytest.mark.parametrize(
    "reason, plain",
    [
        (
            "answer A is vaguer, though B assumes a refund.",
            "Today's answer is vaguer, though the candidate's answer assumes a refund.",
        ),
        (
            "A refund is promised in answer B, while A only says sorry.",
            "A refund is promised in the candidate's answer, while today's answer only says sorry.",
        ),
        ("Both answer a question about vitamin A.", "Both answer a question about vitamin A."),
    ],
)
def test_a_and_b_get_their_names(reason, plain):
    assert worker.who_is_who(reason, {"A": "live", "B": "candidate"}) == plain


@pytest.mark.parametrize(
    "live, candidate, words",
    [
        ((1000, 10), (600, 3.8), "would cost 62% less and answer 0.4 s sooner."),
        ((1000, 10), (2200, 13), "would cost 30% more and answer 1.2 s later."),
        ((1000, 10), (1050, 10.4), "would cost about the same and be about as fast."),
        ((1000, 1), (1000, 20), "would cost 20 times as much and"),
        ((1000, 1), (1000, 2.5), "would cost 2.5 times as much and"),
        ((1000, 0), (1000, 2), "would cost more, because today's answers are free, and"),
        ((1000, 0), (1000, 0), "would be free, like today and"),
        ((1000, 2), (1000, 0), "would cost 100% less and"),
        ((1000, 10), (1000, None), "in 100 of 100 tests."),  # nothing but broken JSON: there is no price
    ],
)
def test_the_conclusion_is_written_by_plain_rules(live, candidate, words):
    def side(p50_ms, cost):
        return {"p50_ms": p50_ms, "cost_of_1000_inr": cost}

    verdicts = {"same": 20, "candidate": 5, "live": 5, "unclear": 9, "no_answer": 0}
    text = conclusion("company/new-cook", side(*live), side(*candidate), verdicts)
    assert (
        text.startswith("No clear difference. ")
        and words in text
        and (candidate[1] is not None or text.endswith(words))
    )
    assert "too little to decide" in conclusion(
        "company/new-cook", side(*live), side(*candidate), {**verdicts, "same": 9}
    )
