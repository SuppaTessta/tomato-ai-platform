"""Shadow tests, the gateway's part: drop a copy of a request into a tray.

What a shadow test is, and what happens with the copies: workers/shadows.py. All that happens here
happens after the customer has been served. The gateway doesn't ask the candidate, doesn't wait for
anybody, and doesn't care whether somebody empties the tray.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any

log = logging.getLogger("tomato.shadow")

STREAM = "shadows"
# If nobody empties the tray, Redis throws the OLDEST copies away. A lost copy doesn't matter. A Redis
# without memory would stop everything, so the tray never holds more than 100 x 50 kB.
MAX_WAITING = 100
MAX_COPY = 50_000                # characters. Longer conversations are not copied: they would also be expensive


async def drop_copy(redis: Any, team: dict[str, Any], trace_id: str, body: dict[str, Any], live: dict[str, Any]) -> None:
    """`live` is what today's model did. Never raises: a request must not fail because of its copy."""
    if random.random() * 100 >= team["shadow_percent"]:       # the dice decide: 10 means one in ten
        return
    try:
        copy = json.dumps({"test_id": str(team["shadow_test"]), "trace_id": trace_id, "body": body, "live": live})
        if len(copy) <= MAX_COPY:
            await redis.xadd(STREAM, {"copy": copy}, maxlen=MAX_WAITING, approximate=False)
    except Exception as e:  # noqa: BLE001
        log.warning("a copy was lost: %r", e)
