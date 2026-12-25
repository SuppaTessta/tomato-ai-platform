"""One question with the official OpenAI library.

  pip install openai
  python examples/first_question.py

Another address:  TOMATO_URL=https://<live link> python examples/first_question.py
"""

import os

import httpx2  # comes with openai
from openai import OpenAI

SITE = os.getenv("TOMATO_URL", "http://localhost").rstrip("/")

# A small test team with a key of its own. Real teams get their key from the control room.
key = httpx2.post(f"{SITE}/api/eval/team", json={}).json()["api_key"]
client = OpenAI(api_key=key, base_url=f"{SITE}/v1")

# "auto" = the team's policy chooses the model. "with_raw_response" also gives us the headers.
question = [{"role": "user", "content": "How long does a refund take at a food delivery app? One sentence."}]
reply = client.chat.completions.with_raw_response.create(model="auto", messages=question)

print(reply.parse().choices[0].message.content)
print()
print("answered by:", reply.headers["x-tomato-provider"], reply.headers["x-tomato-model"])
print("cost:       ₹" + reply.headers["x-tomato-cost-inr"])
print("trace id:  ", reply.headers["x-tomato-trace-id"])
