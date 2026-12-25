"""An answer word by word, and a model that uses a tool of ours.

  pip install openai
  python examples/stream_and_tools.py

Another address:  TOMATO_URL=https://<live link> python examples/stream_and_tools.py
"""

import json
import os

import httpx2  # comes with openai
from openai import OpenAI

SITE = os.getenv("TOMATO_URL", "http://localhost").rstrip("/")
key = httpx2.post(f"{SITE}/api/eval/team", json={}).json()["api_key"]
client = OpenAI(api_key=key, base_url=f"{SITE}/v1")

print("1. A stream")
question = [{"role": "user", "content": "Which dish do you recommend today? Two sentences."}]
for chunk in client.chat.completions.create(model="auto", messages=question, stream=True):
    print(chunk.choices[0].delta.content or "", end="", flush=True)


def order_status(order_id: str) -> dict:
    """Our tool. A real one would look into a database."""
    return {"order_id": order_id, "status": "on the way", "minutes_left": 12}


TOOL = {
    "type": "function",
    "function": {
        "name": "order_status",
        "description": "Where is this order right now?",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
    },
}


def ask(messages: list):
    return client.chat.completions.create(model="auto", messages=messages, tools=[TOOL]).choices[0].message


print("\n\n2. A tool")
messages = [{"role": "user", "content": "Where is my order TMT-1234?"}]
wish = ask(messages)
call = wish.tool_calls[0]
print("the model wants:", call.function.name, call.function.arguments)

# We do what it wants, show it the result, and ask again.
result = order_status(**json.loads(call.function.arguments))
messages += [wish, {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}]
print("and then says:  ", ask(messages).content)
