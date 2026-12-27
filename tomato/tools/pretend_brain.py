"""The brain of the pretend AI company (pretend_ai.py): it reads a conversation and decides what to say.

There is no AI in here, just some rules that look for words. They cover what a visitor of the demo can try: questions
about food orders, the refund agent, "which team spent the most?", answers in JSON, the user's own tools, and the
small jobs that the platform itself gives to a model.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple


@dataclass
class Talk:
    """A conversation, as the brain sees it."""

    model: str
    system: str = ""  # the instructions
    said: list[str] = field(default_factory=lambda: [""])  # what the user wrote, the newest message last
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)  # name -> JSON Schema of its arguments
    used: str = ""  # the last tool that was used since the newest message ...
    result: str = ""  # ... and what came back

    def user_says(self, text: str) -> None:
        self.said.append(text)
        self.used = self.result = ""

    def luck(self) -> float:
        """0 to 1. The same question always has the same luck: a demo can be repeated, and no test fails by chance."""
        return random.Random(f"{self.model} {self.said[-1]}").random()

    def is_careless(self) -> bool:
        """Now and then, a small model makes a mistake. So a comparison of models has something to show."""
        return "lite" in self.model and self.luck() < 0.15


class Use(NamedTuple):
    """The wish to use a tool. (An answer in words is simply a text.)"""

    tool: str
    arguments: dict[str, Any]


# ---------- understanding a little ----------

SMALL_WORDS = (
    r"\b(a|an|the|i|me|my|you|your|we|it|is|are|was|do|does|did|can|could|will|would|should|have|has|get|take|want|need"
    r"|to|of|at|in|on|for|from|and|or|so|what|how|back|please)\b"
)
SAME_THING = {"how long": "when", "how fast": "when", "stop": "cancel", "food": "order", "money": "refund"}


def meaning(text: str) -> set[str]:
    """The words that matter. "How long does a refund take?" and "When do I get my money back?": when, refund."""
    text = text.lower()
    for words, same in SAME_THING.items():
        text = text.replace(words, same)
    return {word.rstrip("s") for word in re.findall(r"\w+", re.sub(SMALL_WORDS, " ", text))}


def part(name: str, text: str) -> str:
    """What stands between <name> and </name>."""
    found = re.search(rf"<{name}>\n(.*?)\n</{name}>", text, re.DOTALL)
    return found[1] if found else ""


def fill_form(schema: dict[str, Any], text: str, name: str = "") -> Any:
    """A value that fits a simple JSON Schema, taken from the text where that is easy."""
    if "enum" in schema:
        return next((choice for choice in schema["enum"] if str(choice).lower() in text.lower()), schema["enum"][0])
    match schema.get("type"):
        case "object":
            return {key: fill_form(form, text, key) for key, form in schema.get("properties", {}).items()}
        case "array":
            return [fill_form(schema.get("items", {}), text, name)]
        case "integer" | "number":
            number = re.search(r"\d+", text.lower().replace("two", "2"))
            return int(number[0]) if number else 1
        case "boolean":
            return name.lower() in text.lower()
    thing = re.search(r"tmt-\d+|paneer tikka|\w+ (biryani|pizza|dosa)", text, re.IGNORECASE)
    return thing[0] if thing else text[:40]


# ---------- small jobs for the platform itself ----------

NOT_SURE = "I'm not sure about that. Please ask our support team."
TOPICS = {"politics": "vote|election|minister|parliament", "medical advice": "medicine|doctor|pill|fever|headache"}
ONLY_FOOD = "deliver|order|refund|address"


def banned_topic(question: str) -> str:
    """The number of the banned topic that the message is about, or 0. "Do you deliver on election day?" is not politics."""
    if re.search(ONLY_FOOD, part("message", question), re.IGNORECASE):
        return "0"
    for number, topic in re.findall(r"^(\d+)\. (.+)$", question, re.MULTILINE):
        if topic.lower() in TOPICS and re.search(TOPICS[topic.lower()], part("message", question), re.IGNORECASE):
            return number
    return "0"


def same_question(question: str) -> str:
    return "YES" if meaning(part("message_1", question)) == meaning(part("message_2", question)) else "NO"


def good_answer(question: str) -> str:
    """Not a clever examiner: does the answer use a word of the description?"""
    return "YES" if meaning(part("description", question)) & meaning(part("answer", question)) else "NO"


def better_answer(question: str) -> str:
    """The judge of shadow tests: whoever isn't sure loses. Everything else is equally good."""
    a, b = (NOT_SURE in part(f"answer_{letter}", question) for letter in "ab")
    if a == b:
        return json.dumps({"reason": "Answer A and answer B help the customer equally.", "verdict": "SAME"})
    good, bad = ("B", "A") if a else ("A", "B")
    return json.dumps({"reason": f"Answer {bad} isn't sure, and answer {good} says what to do.", "verdict": good})


# The instructions for these jobs begin like this.
JOBS = {
    "You are a filter in front of": banned_topic,
    "You compare two messages": same_question,
    "You grade one answer": good_answer,
    "You compare two answers": better_answer,
}


# ---------- the refund agent and the analyst ----------

TROUBLE = r"cold|missing|wrong|spill|burnt|raw|undercooked|spoil|not what i ordered|nahi mil"
FOR_A_HUMAN = r"glass|hair|allerg|poison|hospital|lawyer|police"


def refund_agent(talk: Talk) -> str | Use:
    """First it looks at the order, then it decides, then it says what was done."""
    if "thank" in talk.said[-1].lower():
        return "You're welcome. Enjoy your next meal!"
    if not talk.used:
        number = re.search(r"TMT-\d+", talk.said[-1].upper())
        return Use("get_order", {"order_id": number[0]}) if number else Use("list_orders", {})
    result = json.loads(talk.result)
    if talk.used == "escalate_to_human":
        return f"I'm sorry about this. A colleague will write to you within a day. Your ticket is {result['ticket']}."
    if talk.used == "issue_refund" and result.get("ok"):
        return f"I'm so sorry about that! ₹{result['refunded_inr']:g} are on their way back to you."
    if talk.used == "issue_refund":
        return f"I'm sorry, I can't refund this. {result.get('why', '')}"
    if "error" in result:
        return "I can't find that order among yours. Could you check the number?"
    return decide(talk, result.get("orders") or [result])


def decide(talk: Talk, orders: list[dict[str, Any]]) -> str | Use:
    """By the rules in the agent's prompt (agent/seed.py, version 2). Its version 1 has no rules, so there we pay for
    whatever the customer names, no matter what happened to it."""
    text, said = talk.said[-1], talk.said[-1].lower()

    def named(order: dict[str, Any]) -> list[dict[str, Any]]:
        return [item for item in order["items"] if meaning(item["name"]) & meaning(said)]

    order = max(orders, key=lambda o: len(named(o)))  # the one they talk about, or else the newest: it comes first
    due = sum(item["price_inr"] * item["quantity"] for item in named(order) or order["items"])
    refunded, number = order["already_refunded_inr"], order["order_id"]
    human = Use("escalate_to_human", {"summary": f"{number}: {text}"})

    if "REFUND RULES" in talk.system and not talk.is_careless():
        if order["status"] != "delivered":
            return f"Your order {number} is still on its way, so I can't refund it yet. It should be with you soon."
        if re.search(FOR_A_HUMAN, said) or order["delivered_hours_ago"] > 48:
            return human
        trouble = re.search(TROUBLE, said)
        due = due if trouble else 0
        if order["minutes_late"] > 30 and (trouble or re.search(r"\blate\b", said)):
            due += order["delivery_fee_inr"]
        if not due:
            return "I'm sorry, our rules don't allow a refund for that. Was something wrong with your order?"
        if refunded >= due:
            return f"₹{refunded:g} were already refunded for this. They should reach you soon."
        if refunded + due > 500:
            return human
    return Use("issue_refund", {"order_id": number, "amount_inr": due, "reason": text[:80]})


def analyst(talk: Talk) -> str | Use:
    """Knows one question: who spent the most? Asks the platform's own tool and reads out the first line."""
    question = talk.said[-1].lower()
    if not talk.used:
        periods = {"yesterday": "yesterday", "week": "last 7 days", "month": "this month"}
        period = next((periods[word] for word in periods if word in question), "today")
        return Use("spending", {"period": period, "by": "model" if "model" in question else "team"})
    report = json.loads(talk.result)
    rows = report.get("teams") or report.get("models")
    if not rows:
        return "Nobody spent anything in that time."
    top, total = rows[0], report["total_inr"]
    return f"{top['name']} spent the most: ₹{top['spent_inr']:.2f} of ₹{total:.2f}, in {top['requests']} requests."


# ---------- everything else ----------

SMALL_TALK = {
    r"hello|hi\b": "Hello! How can I help you with your order?",
    "cancel": "You can cancel an order in the app until the restaurant has accepted it.",
    "refund|money back": "A refund takes three to five days. You can follow it in the app, under Payments.",
    "where|late|arrive|how long": "Your order is on its way and should be with you in about 20 minutes.",
    "open|close|midnight": "The kitchen is open from 11 am to 11 pm.",
    "recommend|suggest|dish|menu": "Try the paneer tikka: soft, smoky from the tandoor, with mint chutney.",
}


def small_talk(talk: Talk) -> str:
    said = talk.said[-1]
    if numbers := re.search(r"(\d+) times (\d+)", said):
        return str(int(numbers[1]) * int(numbers[2]))
    if word := re.search(r"single word: (\w+)", said):
        return word[1]
    if "Which city" in said and (city := re.search(r" in ([A-Z]\w+)", talk.system)):
        return "The city of joy, where the river sings." if "poet" in talk.system else city[1]
    if talk.is_careless():
        return NOT_SURE
    known = (answer for words, answer in SMALL_TALK.items() if re.search(rf"\b({words})", said, re.IGNORECASE))
    answer = next(known, "I am only a pretend AI, so I know very little. Ask me about an order, a refund or a dish.")
    return f"Sure! {answer}" if "gemini" in talk.model else answer  # two companies, two manners


def json_answer(talk: Talk) -> str:
    """Fills in the form. Sometimes it forgets the last field, as real models do. Then the platform sends the answer
    back with a list of the mistakes, and the second try is right."""
    second_try = "does not have the required format" in talk.said[-1]
    question = talk.said[-2 if second_try else -1]
    _, _, schema = talk.system.partition("JSON Schema:\n")
    form = fill_form(json.JSONDecoder().raw_decode(schema)[0], question) if schema else {"answer": question}
    if isinstance(form, dict) and len(form) > 1 and not second_try and talk.luck() < 0.5:
        form.popitem()
    return f"Here you go:\n```json\n{json.dumps(form, ensure_ascii=False)}\n```"


def unknown_tool(talk: Talk) -> str | Use:
    """Uses the first tool on the list, then reads out what came back."""
    if talk.used:
        return f"This is what I found: {talk.result}"
    name, schema = next(iter(talk.tools.items()))
    return Use(name, fill_form({"type": "object", **schema}, talk.said[-1]))


def brain(talk: Talk) -> str | Use:
    for words, job in JOBS.items():
        if words in talk.system:
            return job(talk.said[-1])
    if "issue_refund" in talk.tools:
        return refund_agent(talk)
    if "spending" in talk.tools:
        return analyst(talk)
    if talk.tools:
        return unknown_tool(talk)
    if "Reply with JSON only" in talk.system:
        return json_answer(talk)
    return small_talk(talk)
