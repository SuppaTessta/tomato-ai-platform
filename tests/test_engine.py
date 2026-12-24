"""Our phone line to the AI companies, over a real network connection.

The other tests put a stand-in below httpx, so they never touch its engine (aiohttp). Here a tiny
server on this computer plays the company, and does what real servers do: it answers bit by bit,
hangs up in the middle, or simply stays silent.
"""

import asyncio
import json

import pytest

from tomato.config import ProviderConfig
from tomato.providers.base import HttpProvider, ProviderError


class Line(HttpProvider):
    """The plumbing alone, without a translation."""

    async def chat(self, body):
        return await self._post("chat", body)

    async def stream(self, body):
        async for event in self._post_stream("chat", body):
            yield event


class Company:
    """Does with every request what `body["do"]` says."""

    def __init__(self):
        self.calls, self.requests, self.hung_up = 0, 0, asyncio.Event()

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.calls += 1
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                length = next(int(h.split(b":")[1]) for h in head.lower().split(b"\r\n") if h.startswith(b"content-length"))
                do = json.loads(await reader.readexactly(length))["do"]
                self.requests += 1
                await getattr(self, do)(reader, writer)
        except asyncio.IncompleteReadError:
            pass                                  # the customer hung up
        finally:
            writer.close()

    async def say(self, writer, text):
        writer.write(f"{len(text):x}\r\n{text}\r\n".encode())
        await writer.drain()

    async def begin(self, writer):
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
        await self.say(writer, 'data: {"n": 1}\n\n')

    async def all_of_it(self, _, writer):
        await self.begin(writer)
        await self.say(writer, 'data: {"n"')      # an event may be torn in two by the network
        await self.say(writer, ': 2}\n\ndata: [DONE]\n\n')
        await self.say(writer, "")

    async def fall_silent(self, reader, writer):
        await self.begin(writer)
        await reader.read(1)                      # comes back when the customer hangs up
        self.hung_up.set()

    async def hang_up(self, _, writer):
        await self.begin(writer)
        writer.close()

    async def refuse(self, _, writer):
        text = b'{"error": {"message": "Please retry in 7s."}}'
        writer.write(b"HTTP/1.1 429 Too Many Requests\r\ncontent-length: %d\r\n\r\n" % len(text) + text)


@pytest.fixture
async def company():
    company = Company()
    async with await asyncio.start_server(company.answer, "127.0.0.1", 0) as server:
        company.port = server.sockets[0].getsockname()[1]
        yield company


@pytest.fixture
async def line(company):
    line = Line(ProviderConfig("acme", "openai_compat", f"http://127.0.0.1:{company.port}/v1", "secret", ()), {})
    yield line
    assert line.slots.taken == 0                  # whatever happened, nobody still occupies a place
    await line.aclose()


async def test_an_answer_arrives_and_the_connection_is_used_again(company, line):
    for _ in range(3):
        assert [e async for e in line.stream({"do": "all_of_it"})] == [{"n": 1}, {"n": 2}]
    assert company.requests == 3 and company.calls == 1


async def test_the_first_words_come_at_once_and_if_our_customer_leaves_we_hang_up_too(company, line):
    """Otherwise the company would go on writing, and we would pay for words that nobody reads."""
    stream = line.stream({"do": "fall_silent"})
    assert await asyncio.wait_for(anext(stream), 2) == {"n": 1}       # although the rest never comes
    await stream.aclose()
    await asyncio.wait_for(company.hung_up.wait(), 2)


async def test_a_long_silence_is_an_error(company, line):
    line.STREAM_SILENCE_S = 0.1
    with pytest.raises(ProviderError, match="timeout") as e:
        [_ async for _ in line.stream({"do": "fall_silent"})]
    assert not e.value.retry_same                 # we have waited long enough: ask somebody else
    await asyncio.wait_for(company.hung_up.wait(), 2)


async def test_a_company_that_hangs_up_is_an_error(company, line):
    with pytest.raises(ProviderError, match="network error") as e:
        [_ async for _ in line.stream({"do": "hang_up"})]
    assert e.value.retry_same


async def test_a_refusal_is_read_to_the_end(company, line):
    with pytest.raises(ProviderError) as e:
        await line.chat({"do": "refuse"})
    assert e.value.is_busy and e.value.retry_after_s == 7
    assert [e async for e in line.stream({"do": "all_of_it"})] and company.calls == 1     # the line is still good


async def test_nobody_is_there(line, company):
    line.client.base_url = "http://127.0.0.1:1/"
    with pytest.raises(ProviderError, match="network error") as e:
        await line.chat({"do": "all_of_it"})
    assert e.value.retry_same and e.value.counts_against_provider
