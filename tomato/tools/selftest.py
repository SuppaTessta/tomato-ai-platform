"""The self-test after a start: asks every model one question and takes the judges' tour.

Some hosts offer no command line, only a log. There, set the variable SELF_TEST=yes, start the
server (deploy/onebox.sh), and read the result in the log. It costs about a rupee per start, so
remove the variable afterwards.
"""

from __future__ import annotations

import asyncio
import os

import httpx

from tomato.config import own_address
from tomato.tools import check
from tomato.tools.tour import Tour


async def answers(site: str, tries: int = 60, pause_s: float = 3) -> bool:
    """Waits until the site is up. Right after a start, the host may still send visitors elsewhere."""
    async with httpx.AsyncClient(timeout=10) as http:
        for _ in range(tries):
            try:
                if (await http.get(f"{site}/healthz")).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(pause_s)
    return False


async def main() -> None:
    inside = os.environ["GATEWAY_URL"]
    site = own_address() or inside
    if not await answers(site):
        print(f"SELF-TEST  {site} can't be reached from here, so the tour stays inside.")
        site = inside
    await check.main()
    print()
    await Tour(site).run()
    print("SELF-TEST  finished. Now remove the variable SELF_TEST, or every start costs about a rupee.")


if __name__ == "__main__":
    asyncio.run(main())
