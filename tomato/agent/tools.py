"""What the agent can DO. The model only sees these descriptions, never the code behind them.

A good description is half of an agent: it says when to use the tool, and when not to.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from tomato.agent import shop


def _tool(name: str, description: str, **fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": fields,
                "required": list(fields),
                "additionalProperties": False,
            },
        },
    }


TOOLS = [
    _tool(
        "list_orders",
        "All recent orders of the customer you are talking to. Use it when they don't say which order they mean.",
    ),
    _tool(
        "get_order",
        "One order of this customer: items, prices, how late it was, what was already refunded. Always look at the order "
        "before you decide anything.",
        order_id={"type": "string", "description": "For example TMT-1042"},
    ),
    _tool(
        "issue_refund",
        "Pays money back at once. Only call it when the refund rules allow it. The answer says whether it worked: never "
        'promise a refund before you have seen "ok": true.',
        order_id={"type": "string"},
        amount_inr={"type": "number", "description": "In rupees"},
        reason={"type": "string", "description": "One short sentence"},
    ),
    _tool(
        "escalate_to_human",
        "Hands the case to a human colleague. For everything the rules don't let you decide.",
        summary={"type": "string", "description": "What happened and what the customer wants, for the colleague"},
    ),
]


async def run_tool(pool: asyncpg.Pool, chat_id: UUID, customer: str, call: dict[str, Any]) -> dict[str, Any]:
    """Does what the model asked for. Mistakes of the model come back as an answer it can learn
    from, never as a crash. Who the customer is comes from us, not from the model."""
    name = (call.get("function") or {}).get("name")
    try:
        args = json.loads((call.get("function") or {}).get("arguments") or "{}")
        if not isinstance(args, dict):
            raise ValueError("the arguments must be an object")
        match name:
            case "list_orders":
                return {"orders": await shop.orders(pool, chat_id, customer)}
            case "get_order":
                found = await shop.order(pool, chat_id, customer, str(args["order_id"]))
                return found or {"error": "This customer has no such order."}
            case "issue_refund":
                return await shop.refund(
                    pool,
                    chat_id,
                    customer,
                    str(call.get("id")),
                    str(args["order_id"]),
                    float(args["amount_inr"]),
                    str(args.get("reason", "")),
                )
            case "escalate_to_human":
                return await shop.hand_over(pool, chat_id, str(args["summary"]))
        return {"error": f"There is no tool '{name}'."}
    except KeyError as e:
        return {"error": f"The argument {e} is missing."}
    except (ValueError, TypeError) as e:
        return {"error": f"These arguments can't be used: {e}"}
