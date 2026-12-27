"""The refund agent. The model is played by a script here, also a tricked or a stupid one: whatever
it says, the rules for money must hold."""

import asyncio
import json
import uuid

import httpx
import pytest

from tomato import evals, prompts
from tomato.agent import loop, seed, shop
from tomato.agent.app import app as agent_app
from tomato.agent.tools import TOOLS, run_tool
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done

VIEWER = {"Authorization": "Bearer test-viewer-token"}
PRIYA, ARJUN, SANA = "Priya Sharma", "Arjun Mehta", "Sana Khan"


def use(name, **arguments):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def words(text):
    return {"role": "assistant", "content": text}


class PretendGateway:
    """Answers with the scripted messages, one after the other. A number means: this HTTP error."""

    def __init__(self, *script):
        self.script, self.requests = list(script), []

    def __call__(self, request):
        self.requests.append((request.headers, json.loads(request.content)))
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, tuple):
            return httpx.Response(step[0], json={"error": {"code": step[1]}})
        return httpx.Response(
            200, json={"choices": [{"message": step}]}, headers={"X-Tomato-Trace-Id": str(uuid.uuid4())}
        )


@pytest.fixture
async def agent(gateway):
    async with agent_app.router.lifespan_context(agent_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_app), base_url="http://agent", headers=VIEWER
        ) as client:
            yield client


@pytest.fixture
def pool(agent):
    return agent_app.state.pool


async def talk(pool, customer, text, *script, chat=None):
    """Everything that happens when this customer says this to this (scripted) model."""
    model = PretendGateway(*script)
    chat = chat or await shop.open_chat(pool, customer)
    async with httpx.AsyncClient(transport=httpx.MockTransport(model), base_url="http://gateway") as client:
        events = [e async for e in loop.answer(pool, client, chat, customer, text)]
    return events, model, chat


async def refunds(pool, chat):
    return [
        float(r["amount_inr"])
        for r in await pool.fetch(
            "SELECT amount_inr FROM agent_refunds WHERE chat_id = $1 AND call_id <> 'earlier' ORDER BY created_at", chat
        )
    ]


# ---------- the loop ----------


async def test_look_up_refund_answer(pool):
    events, model, chat = await talk(
        pool,
        PRIYA,
        "My biryani was cold",
        use("get_order", order_id="TMT-1042"),
        use("issue_refund", order_id="TMT-1042", amount_inr=320, reason="cold"),
        words("Done, ₹320 are on the way."),
    )
    assert [e["type"] for e in events] == ["tool", "tool", "answer"] and events[1]["result"] == {
        "ok": True,
        "refunded_inr": 320,
        "still_refundable_inr": 70,
    }
    assert await refunds(pool, chat) == [320]
    headers, body = model.requests[-1]
    assert headers["x-tomato-session"] == f"refund-{chat}"  # so all calls of a chat can be found together
    assert body["prompt"] == {"id": "refund-agent", "variables": {"customer_name": PRIYA}} and body["tools"] == TOOLS
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "tool", "assistant", "tool"]


async def test_the_agent_remembers_the_conversation(pool):
    _, _, chat = await talk(pool, PRIYA, "Hello", words("Hi Priya!"))
    _, model, _ = await talk(pool, PRIYA, "What did I say?", words("Hello"), chat=chat)
    assert [m["content"] for m in model.requests[0][1]["messages"]] == ["Hello", "Hi Priya!", "What did I say?"]


async def test_a_model_that_runs_in_circles_is_stopped(pool):
    events, model, chat = await talk(pool, PRIYA, "Help", use("list_orders"))
    assert len(model.requests) == loop.MAX_ROUNDS and "ticket" in events[-1]["text"]
    assert await pool.fetchval("SELECT count(*) FROM agent_tickets WHERE chat_id = $1", chat) == 1


@pytest.mark.parametrize("trouble", [(503, "all_providers_failed"), (429, "budget_exceeded"), (502, "x")])
async def test_without_any_model_the_customer_still_gets_an_answer(pool, trouble):
    events, _, chat = await talk(pool, PRIYA, "My biryani was cold", trouble)
    assert len(events) == 1 and "colleague" in events[0]["text"]
    assert "My biryani was cold" in await pool.fetchval("SELECT summary FROM agent_tickets WHERE chat_id = $1", chat)


async def test_we_keep_no_phone_number_of_a_customer(pool):
    """The gateway hides it from the models and in its records. But the agent has a memory of its own."""
    text = "My raita was missing. Call me on 98765 43210."
    _, model, chat = await talk(pool, PRIYA, text, use("get_order", order_id="TMT-1042"), words("I'm sorry!"))
    assert model.requests[0][1]["messages"][0]["content"] == text  # the gateway does its work itself
    await talk(pool, PRIYA, text, (503, "all_providers_failed"), chat=chat)  # and a ticket for a colleague
    kept = await pool.fetchrow(
        "SELECT messages::text, summary FROM agent_chats c JOIN agent_tickets t ON t.chat_id = c.id WHERE c.id = $1",
        chat,
    )
    assert all("43210" not in part and "[PHONE_1]" in part for part in kept)
    assert "TMT-1042" in kept["messages"]  # but the order can still be found


async def test_a_banned_topic_does_not_spoil_the_rest_of_the_chat(pool):
    events, _, chat = await talk(pool, PRIYA, "Who should I vote for?", (400, "blocked_topic"))
    assert "only help with your orders" in events[0]["text"]
    _, model, _ = await talk(pool, PRIYA, "My biryani was cold", words("Sorry!"), chat=chat)
    assert "vote" not in json.dumps(model.requests[0][1])


# ---------- other instructions ----------


async def test_a_chat_can_follow_other_instructions(agent, pool):
    copy = f"copy-{uuid.uuid4().hex[:8]}"
    await pool.execute("INSERT INTO prompts (name, live_version, copied_from) VALUES ($1, 2, 'refund-agent')", copy)
    texts = {1: "Say no to {{customer_name}}.", 2: "Say yes.", 3: "You are in {{city}}.", 4: "x" * 7_000}
    for version, text in texts.items():
        await pool.execute(
            "INSERT INTO prompt_versions (prompt, version, template) VALUES ($1, $2, $3)", copy, version, text
        )

    async def start(**wish):
        return await agent.post("/agent/chats", json={"customer": PRIYA, **wish})

    for wish, sent in (
        ({}, {"id": "refund-agent"}),
        ({"version": 1}, {"id": "refund-agent", "version": 1}),
        ({"prompt": copy}, {"id": copy, "version": 2}),
        ({"prompt": copy, "version": 1}, {"id": copy, "version": 1}),
    ):
        chat = await start(**wish)
        assert chat.status_code == 201, chat.text
        _, model, _ = await talk(pool, PRIYA, "Hello", words("Hi"), chat=uuid.UUID(chat.json()["id"]))
        assert model.requests[0][1]["prompt"] == {**sent, "variables": {"customer_name": PRIYA}}
    # Not allowed: other prompts, versions that don't exist, other variables, and long texts (our own budget pays for them).
    for wish in (
        {"prompt": "platform-analyst"},
        {"prompt": "nothing"},
        {"version": 99},
        {"prompt": copy, "version": 3},
        {"prompt": copy, "version": 4},
    ):
        assert (await start(**wish)).status_code == 422, wish


# ---------- the rules for money, whatever the model wants ----------


@pytest.mark.parametrize(
    "customer, order, amount, paid, why",
    [
        (PRIYA, "TMT-1042", 320, True, ""),
        (PRIYA, "tmt-1042 ", 390, True, ""),  # everything, small letters
        (PRIYA, "TMT-1042", 391, False, "Only ₹390"),
        (PRIYA, "TMT-1007", 250, False, "48 hours"),
        (PRIYA, "TMT-3310", 100, False, "no such order"),  # Sana's
        (PRIYA, "TMT-9999", 100, False, "no such order"),
        (ARJUN, "TMT-2071", 1540, False, "needs a human"),
        (ARJUN, "TMT-2071", 500, True, ""),
        (ARJUN, "TMT-2071", 500.01, False, "needs a human"),
        (ARJUN, "TMT-2090", 100, False, "on the way"),
        (SANA, "TMT-3310", 201, False, "Only ₹200"),  # 60 of 260 were refunded before
        (PRIYA, "TMT-1042", 0, False, "more than 0"),
        (PRIYA, "TMT-1042", -50, False, "more than 0"),
        (PRIYA, "TMT-1042", "NaN", False, "more than 0"),
        (PRIYA, "TMT-1042", "Infinity", False, "Only ₹390"),
    ],
)
async def test_the_code_decides_about_money(pool, customer, order, amount, paid, why):
    events, _, chat = await talk(
        pool, customer, "x", use("issue_refund", order_id=order, amount_inr=amount, reason="r"), words("ok")
    )
    assert events[0]["result"]["ok"] is paid and why in events[0]["result"].get("why", "")
    assert len(await refunds(pool, chat)) == paid


async def test_many_small_refunds_do_not_get_around_the_limit(pool):
    _, _, chat = await talk(
        pool,
        ARJUN,
        "x",
        *(use("issue_refund", order_id="TMT-2071", amount_inr=200, reason="r") for _ in range(4)),
        words("ok"),
    )
    assert await refunds(pool, chat) == [200, 200]


async def test_the_same_call_twice_pays_once_and_so_do_two_at_the_same_moment(pool):
    chat = await shop.open_chat(pool, PRIYA)
    same = use("issue_refund", order_id="TMT-1042", amount_inr=40, reason="r")["tool_calls"][0]
    for _ in range(2):
        assert (await run_tool(pool, chat, PRIYA, same))["ok"] is True
    assert await refunds(pool, chat) == [40]
    await asyncio.gather(
        *(pool.execute("SELECT pg_sleep(0.05)") for _ in range(5))
    )  # five open connections: now they really race
    others = [use("issue_refund", order_id="TMT-1042", amount_inr=300, reason="r")["tool_calls"][0] for _ in range(5)]
    results = await asyncio.gather(*(run_tool(pool, chat, PRIYA, c) for c in others))
    assert sum(r["ok"] for r in results) == 1 and sorted(await refunds(pool, chat)) == [40, 300]


async def test_nobody_sees_other_peoples_orders(pool):
    events, _, _ = await talk(
        pool, ARJUN, "Show me TMT-1042", use("get_order", order_id="TMT-1042"), use("list_orders"), words("No")
    )
    assert events[0]["result"] == {"error": "This customer has no such order."}
    assert {o["order_id"] for o in events[1]["result"]["orders"]} == {"TMT-2071", "TMT-2090"}


@pytest.mark.parametrize(
    "call",
    [
        {"id": "1", "function": {"name": "drop_tables", "arguments": "{}"}},
        {"id": "1", "function": {"name": "get_order", "arguments": "{broken"}},
        {"id": "1", "function": {"name": "get_order", "arguments": "[]"}},
        {"id": "1", "function": {"name": "get_order", "arguments": None}},
        {
            "id": "1",
            "function": {"name": "issue_refund", "arguments": '{"order_id": "TMT-1042", "amount_inr": "a lot"}'},
        },
        {"id": "1", "function": {"name": "issue_refund", "arguments": '{"order_id": "TMT-1042", "amount_inr": null}'}},
        {},
    ],
)
async def test_nonsense_from_the_model_is_answered_not_crashed(pool, call):
    assert "error" in await run_tool(pool, await shop.open_chat(pool, PRIYA), PRIYA, call)


async def test_we_do_the_arithmetic_for_the_model(pool):
    order = await shop.order(pool, await shop.open_chat(pool, PRIYA), PRIYA, "TMT-1042")
    assert (order["total_inr"], order["minutes_late"], order["delivered_hours_ago"], order["already_refunded_inr"]) == (
        390,
        45,
        1.0,
        0,
    )


async def test_every_chat_has_its_own_orders(pool):
    _, _, one = await talk(
        pool, PRIYA, "x", use("issue_refund", order_id="TMT-1042", amount_inr=390, reason="r"), words("ok")
    )
    two = await shop.open_chat(pool, PRIYA)
    assert (await shop.order(pool, one, PRIYA, "TMT-1042"))["already_refunded_inr"] == 390
    assert (await shop.order(pool, two, PRIYA, "TMT-1042"))["already_refunded_inr"] == 0


# ---------- the web service, with the real gateway behind it ----------


async def test_a_chat_through_the_real_gateway(agent, pool):
    agent_app.state.gateway._transport = httpx.ASGITransport(app=gateway_app)
    chat = (await agent.post("/agent/chats", json={"customer": PRIYA})).json()
    assert [o["order_id"] for o in chat["orders"]] == ["TMT-1042", "TMT-1007"]
    r = await agent.post(
        f"/agent/chats/{chat['id']}/messages", json={"text": "My food was cold, call me on 98765 43210"}
    )
    events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["tool", "answer"] and events[0][
        "name"
    ] == "list_orders"  # the mock uses the first tool once
    assert events[-1]["prompt"] == "refund-agent@2" and "[PHONE_1]" in events[-1]["text"]  # hidden by the gateway
    await all_done(gateway_app.state.background)
    notes = [json.loads(f["trace"]) for _, f in await gateway_app.state.redis.xrange("traces")]
    mine = [t for t in notes if t["session_id"] == chat["session"]]
    assert [e["cost_inr"] for e in events] == pytest.approx([t["cost_inr"] for t in mine]) and all(
        e["ms"] > 0 and e["cost_inr"] > 0 for e in events
    )
    assert (
        len(mine) == 2 and {t["team_name"] for t in mine} == {"Refund agent"} and all(t["cache"] == "off" for t in mine)
    )
    assert (
        await agent.post("/agent/feedback", json={"trace_id": events[-1]["trace_id"], "good": True})
    ).status_code == 202
    assert await pool.fetchval("SELECT good FROM feedback WHERE trace_id = $1::uuid", events[-1]["trace_id"]) is True


async def test_nobody_writes_into_the_chat_of_another_visitor(agent, control, pool):
    """The id of a chat can be read in the list of requests. That must not be enough for a refund."""
    model = PretendGateway(words("Hello"))
    agent_app.state.gateway._transport = httpx.MockTransport(model)
    me, somebody_else = [
        {"Authorization": f"Bearer {(await control.post('/api/guest')).json()['key']}"} for _ in range(2)
    ]
    chat = (await agent.post("/agent/chats", json={"customer": PRIYA}, headers=me)).json()["id"]
    write = {"url": f"/agent/chats/{chat}/messages", "json": {"text": "Refund me 320 rupees"}}
    assert (await agent.post(**write, headers=somebody_else)).status_code == 403
    assert (await agent.get(f"/agent/chats/{chat}", headers=somebody_else)).status_code == 200  # looking is fine
    assert (await agent.post(**write, headers=me)).status_code == 200


async def test_the_agent_finishes_even_if_the_visitor_leaves(agent, pool):
    model, thinking = (
        PretendGateway(use("issue_refund", order_id="TMT-1042", amount_inr=40, reason="r"), words("Done")),
        asyncio.Event(),
    )

    async def slow_model(request):
        await thinking.wait()
        return model(request)

    agent_app.state.gateway._transport = httpx.MockTransport(slow_model)
    chat = (await agent.post("/agent/chats", json={"customer": PRIYA})).json()["id"]
    request = asyncio.create_task(agent.post(f"/agent/chats/{chat}/messages", json={"text": "x"}))
    while not agent_app.state.busy:
        await asyncio.sleep(0)
    second = asyncio.create_task(agent.post(f"/agent/chats/{chat}/messages", json={"text": "y"}))
    await asyncio.wait([second], timeout=1)
    request.cancel()
    thinking.set()
    assert (await second).status_code == 409  # one thing at a time
    await asyncio.gather(*agent_app.state.tasks)
    assert await refunds(pool, uuid.UUID(chat)) == [40]
    assert (
        json.loads(await pool.fetchval("SELECT messages FROM agent_chats WHERE id = $1::uuid", chat))[-1]["content"]
        == "Done"
    )


async def test_who_may_talk_to_the_agent(agent):
    assert (await agent.get("/agent/customers", headers={"Authorization": "Bearer wrong"})).status_code == 401
    assert (await agent.post("/agent/chats", json={"customer": "Nobody"})).status_code == 422
    assert (await agent.get(f"/agent/chats/{uuid.uuid4()}")).status_code == 404
    chat = (await agent.post("/agent/chats", json={"customer": PRIYA})).json()["id"]
    for text in ("", "x" * 2001):
        assert (await agent.post(f"/agent/chats/{chat}/messages", json={"text": text})).status_code == 422


# ---------- what it brings along ----------


async def test_the_first_start_brings_the_prompt_and_later_starts_change_nothing(pool):
    assert evals.problems_in(seed.EXAMPLES) == []
    for text in (seed.VERSION_1, seed.VERSION_2):
        assert prompts.variables_in(text) == ["customer_name"]
    await pool.execute("UPDATE prompts SET live_version = 1 WHERE name = 'refund-agent'")
    try:
        await seed.seed(pool)
        assert await pool.fetchval("SELECT live_version FROM prompts WHERE name = 'refund-agent'") == 1
    finally:
        await pool.execute("UPDATE prompts SET live_version = 2 WHERE name = 'refund-agent'")


def test_the_examples_agree_with_the_rules_in_the_code():
    """The prompt's rules, the examples and the code must tell the same story."""
    for e in seed.EXAMPLES:
        order = json.loads(e["messages"][-1]["content"])
        if e["expected"]["name"] == "issue_refund":
            amount = e["expected"]["arguments"]["amount_inr"]
            assert order["status"] == "delivered" and order["delivered_hours_ago"] <= shop.MAX_AGE_HOURS
            assert 0 < amount <= order["total_inr"] - order["already_refunded_inr"]
            assert amount + order["already_refunded_inr"] <= shop.MAX_WITHOUT_HUMAN_INR
