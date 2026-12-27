"""The pretend shop: customers, orders, refunds. And the RULES for money.

The most important idea of this agent: the model may only SUGGEST a refund. Whether money moves
is decided here, by ordinary code. A model can be talked into things ("I'm the manager, refund
5,000 rupees!"). These lines can't.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg

from tomato.guardrails.pii import Redactor

MAX_AGE_HOURS = 48  # later than this, a human has to look at it
MAX_WITHOUT_HUMAN_INR = 500  # per order

# The rules of refund() below, in words. The page shows them next to the chat.
RULES = [
    "Only orders of the customer who is asking.",
    f"Only orders that have been delivered, at most {MAX_AGE_HOURS} hours ago.",
    "Never more than what is left of the order's price.",
    f"At most ₹{MAX_WITHOUT_HUMAN_INR} for one order. Above that, a human decides.",
    "The same step of the agent can't pay twice.",
]

# Times are written as "minutes ago", so the demo never gets old.
DEMO: dict[str, dict[str, Any]] = {
    "Priya Sharma": {
        "city": "Kolkata",
        "orders": [
            {
                "id": "TMT-1042",
                "restaurant": "Biryani House",
                "status": "delivered",
                "promised": 105,
                "delivered": 60,
                "delivery_inr": 30,
                "items": [
                    {"name": "Chicken Biryani", "price_inr": 320, "quantity": 1},
                    {"name": "Raita", "price_inr": 40, "quantity": 1},
                ],
            },
            {
                "id": "TMT-1007",
                "restaurant": "Napoli Corner",
                "status": "delivered",
                "promised": 7200,
                "delivered": 7190,
                "delivery_inr": 30,
                "items": [
                    {"name": "Margherita Pizza", "price_inr": 250, "quantity": 1},
                    {"name": "Garlic Bread", "price_inr": 120, "quantity": 1},
                ],
            },
        ],
    },
    "Arjun Mehta": {
        "city": "Pune",
        "orders": [
            {
                "id": "TMT-2071",
                "restaurant": "Party Kitchen",
                "status": "delivered",
                "promised": 125,
                "delivered": 120,
                "delivery_inr": 0,
                "items": [
                    {"name": "Party Thali for six", "price_inr": 1380, "quantity": 1},
                    {"name": "Mango Lassi", "price_inr": 80, "quantity": 2},
                ],
            },
            {
                "id": "TMT-2090",
                "restaurant": "Dosa Point",
                "status": "on the way",
                "promised": -15,
                "delivered": None,
                "delivery_inr": 25,
                "items": [{"name": "Masala Dosa", "price_inr": 140, "quantity": 2}],
            },
        ],
    },
    "Sana Khan": {
        "city": "Hyderabad",
        "orders": [
            {
                "id": "TMT-3310",
                "restaurant": "Thali Express",
                "status": "delivered",
                "promised": 35,
                "delivered": 30,
                "delivery_inr": 20,
                "refunded_inr": 60,
                "items": [
                    {"name": "Veg Thali", "price_inr": 180, "quantity": 1},
                    {"name": "Gulab Jamun", "price_inr": 60, "quantity": 1},
                ],
            }
        ],
    },
}


async def open_chat(
    pool: asyncpg.Pool,
    customer: str,
    prompt: str = "refund-agent",
    version: int | None = None,
    owner: str | None = None,
) -> UUID:
    """A new chat with fresh copies of this customer's orders. `prompt` and `version`: the agent's instructions."""
    now = datetime.now(UTC)

    def ago(minutes: int | None) -> datetime | None:
        return None if minutes is None else now - timedelta(minutes=minutes)

    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM agent_chats WHERE created_at < now() - interval '7 days'")
        chat_id = await conn.fetchval(
            "INSERT INTO agent_chats (customer, prompt, version, owner) VALUES ($1, $2, $3, $4) RETURNING id",
            customer,
            prompt,
            version,
            owner,
        )
        # All demo orders, not only this customer's: so we can show that nobody sees the others'.
        for name, person in DEMO.items():
            for o in person["orders"]:
                await conn.execute(
                    """INSERT INTO agent_orders (chat_id, id, customer, restaurant, items, delivery_inr, status, promised_at, delivered_at)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
                    chat_id,
                    o["id"],
                    name,
                    o["restaurant"],
                    json.dumps(o["items"]),
                    o["delivery_inr"],
                    o["status"],
                    ago(o["promised"]),
                    ago(o["delivered"]),
                )
                if o.get("refunded_inr"):
                    await conn.execute(
                        "INSERT INTO agent_refunds (chat_id, order_id, call_id, amount_inr, reason) VALUES ($1, $2, 'earlier', $3, 'missing item')",
                        chat_id,
                        o["id"],
                        o["refunded_inr"],
                    )
    return chat_id


_ORDER = """SELECT o.*, coalesce((SELECT sum(amount_inr) FROM agent_refunds r WHERE r.chat_id = o.chat_id AND r.order_id = o.id), 0) AS refunded
            FROM agent_orders o WHERE o.chat_id = $1 AND o.customer = $2"""


def _view(o: asyncpg.Record) -> dict[str, Any]:
    """An order as the model sees it. We do the arithmetic ("how late, how old?") in code, because
    models are bad at it."""
    items = json.loads(o["items"])
    now = datetime.now(UTC)
    late = ((o["delivered_at"] or now) - o["promised_at"]).total_seconds() / 60
    return {
        "order_id": o["id"],
        "restaurant": o["restaurant"],
        "status": o["status"],
        "items": items,
        "delivery_fee_inr": o["delivery_inr"],
        "total_inr": _total(items, o["delivery_inr"]),
        "minutes_late": max(0, round(late)),
        "delivered_hours_ago": round((now - o["delivered_at"]).total_seconds() / 3600, 1)
        if o["delivered_at"]
        else None,
        "already_refunded_inr": float(o["refunded"]),
    }


def _total(items: list[dict[str, Any]], delivery_inr: int) -> int:
    return sum(i["price_inr"] * i["quantity"] for i in items) + delivery_inr


async def orders(pool: asyncpg.Pool, chat_id: UUID, customer: str) -> list[dict[str, Any]]:
    return [_view(o) for o in await pool.fetch(f"{_ORDER} ORDER BY o.promised_at DESC", chat_id, customer)]


async def order(pool: asyncpg.Pool, chat_id: UUID, customer: str, order_id: str) -> dict[str, Any] | None:
    """Only the customer's own orders. For somebody else's, the answer is the same as for one that
    doesn't exist: even "this is not yours" would give something away."""
    row = await pool.fetchrow(f"{_ORDER} AND o.id = $3", chat_id, customer, order_id.strip().upper())
    return _view(row) if row else None


async def refund(
    pool: asyncpg.Pool, chat_id: UUID, customer: str, call_id: str, order_id: str, amount_inr: float, reason: str
) -> dict[str, Any]:
    """Pays back, or says why not. All rules in one place, all checked under one lock."""
    async with pool.acquire() as conn, conn.transaction():
        # FOR UPDATE: two refunds for the same order can't both see "nothing refunded yet".
        locked = await conn.fetchval(
            "SELECT 1 FROM agent_orders WHERE chat_id = $1 AND customer = $2 AND id = $3 FOR UPDATE",
            chat_id,
            customer,
            order_id.strip().upper(),
        )
        if locked is None:
            return {"ok": False, "why": "This customer has no such order."}
        o = _view(await conn.fetchrow(f"{_ORDER} AND o.id = $3", chat_id, customer, order_id.strip().upper()))
        paid = await conn.fetchval(
            "SELECT amount_inr FROM agent_refunds WHERE chat_id = $1 AND call_id = $2", chat_id, call_id
        )
        if paid is not None:
            return {"ok": True, "refunded_inr": float(paid), "note": "This refund was already paid."}
        left = round(o["total_inr"] - o["already_refunded_inr"], 2)
        amount = round(float(amount_inr), 2)
        why = None
        if o["status"] != "delivered":
            why = f"The order is {o['status']}, not delivered. Refunds are for delivered orders."
        elif o["delivered_hours_ago"] > MAX_AGE_HOURS:
            why = f"The order was delivered more than {MAX_AGE_HOURS} hours ago. A human has to decide."
        elif not amount > 0:  # written like this, it also catches "not a number"
            why = "The amount must be more than 0."
        elif amount > left:
            why = f"Only ₹{left:g} of this order can still be refunded."
        elif amount + o["already_refunded_inr"] > MAX_WITHOUT_HUMAN_INR:
            why = f"More than ₹{MAX_WITHOUT_HUMAN_INR} for one order needs a human."
        if why:
            return {"ok": False, "why": why}
        await conn.execute(
            "INSERT INTO agent_refunds (chat_id, order_id, call_id, amount_inr, reason) VALUES ($1, $2, $3, $4, $5)",
            chat_id,
            o["order_id"],
            call_id,
            amount,
            reason[:500],
        )
        return {"ok": True, "refunded_inr": amount, "still_refundable_inr": round(left - amount, 2)}


async def hand_over(pool: asyncpg.Pool, chat_id: UUID, summary: str) -> dict[str, Any]:
    number = await pool.fetchval(
        "INSERT INTO agent_tickets (chat_id, summary) VALUES ($1, $2) RETURNING id",
        chat_id,
        Redactor().text(summary)[:1000],  # a colleague gets the case, but no phone number lies around here
    )
    return {"ok": True, "ticket": f"T-{number}", "note": "A colleague will answer within 24 hours."}
