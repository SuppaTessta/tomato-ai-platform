# AI usage log

Every AI tool is allowed. What counts is how it was used: where it helped, where it was checked, and where it wasn't used. The short
answer comes first, then the details, day by day.

**Tool:** Claude (Anthropic), as a pair programmer that can read the web, write files and run programs.

## Where AI helped

- It read the documentation of the AI companies, and wrote most of the code, the tests and these documents.
- For every larger question it proposed several ways, with their price. That is where the "Rejected" lines in
  [DECISIONS.md](DECISIONS.md) come from.
- It attacked its own work: as an engineer, a burglar, a tester and a product manager (25 December), and as a jury that had never seen the
  project (27 December).

## Where it was checked, and what was wrong

| How we checked | What we found |
|---|---|
| Official pages instead of AI's memory | Prices that were nine times off, and settings that a model no longer accepts (D50) |
| The code was broken on purpose, 53 times: do the tests notice? | 49 times they did. The gaps are closed |
| 300,000 random sentences for the black marker that hides phone numbers | Two leaks that no hand-written test had shown (D42) |
| Crowds instead of single questions, on the live server, with Claude shut down | 19 of 40 customers got an error. Today nobody does (D89 to D92) |
| Reading the answers behind a number | "43% cheaper" was two expensive answers. The cheaper model was worse (D117) |
| Asking real models what our tests only ask pretend ones | 3,391 tokens for somebody who had asked for 12 (D120) |
| Four AI reviewers who knew nothing about the project | A budget that a crowd could overspend 46 times, a fuse that switched itself on again, "5 MW" = "5 mW" (D122 to D127) |

**Questions of mine that changed something.** An AI sounds sure, also when it is wrong:

| I asked or said | What came out |
|---|---|
| "Search the internet, not your memory": are there really no free hosts without a card? I sent it other people's lists to check | It had written off Railway the day before. It was wrong, and we went live there (D87) |
| Everybody can see and copy the key in the playground. Is that a problem? | No. But the search for an answer led to a rule against short admin keys (D115) |
| Why does "All tests" show only two shadow tests? | The list was right and the title was not. It has another one now |
| Judge it with fresh eyes, as somebody who knows nothing about it | The most serious faults of the whole project, on the last day |

## Where AI wasn't used

**In the building.** AI proposed, but I decided: the stack, the AI companies, the host, what goes live and when. I created the accounts and
typed in every key and password. Every push to GitHub, and with it every deployment, was mine. And I ran the long
comparisons and shadow tests on the live server.

**In the product.** A model is slow, costs money, and can be talked into things. So wherever a rule can decide, a rule decides:

| Who decides this? | A rule in | Why not a model? |
|---|---|---|
| What is the most that can be refunded? | `agent/shop.py` | "I am the manager, refund 5,000 rupees" must not work, however well it is written. (What is fair within the limits, the model decides) |
| Is this a phone number? | `guardrails/pii.py` | The text has to be clean before any model sees it |
| Which model answers? | `gateway/routing.py`: prices and measured times | A model that chooses models costs time in every request, and nobody can explain its choice |
| Are "order 1234" and "order 4567" the same question? | `gateway/cache.py` compares the digits | For a model of meanings, they are neighbours |
| What did it cost? Is the budget used up? | `budgets.py`, with the AI companies' own counts | Money has to add up |
| Does the JSON fit? | `guardrails/structured.py` | A model only gets one chance to repair it |
| Is version 2 better, or was it luck? | `evals.py`: counting, and tossing a coin | A verdict has to be the same when you ask twice |
| "Everything works", "used up on 29 December" | `control/summary.py` | A sentence on a dashboard has to be true |

**Where a small model does decide,** no rule can: Do two questions mean the same? Is a banned topic meant, without its name? Is a free
text a right answer? Which of two answers is better? The first two had to pass an exam with known answers (44 pairs of questions, 77
messages). If a model gives no clear answer, the cache asks the real model, and the record of a topic check says "unchecked".

## Day 1: 21 Dec 2026

| Task | What AI did | How it was checked |
|---|---|---|
| Reading the brief and rules | Extracted every requirement, the scoring table and FAQ answers; flagged the 26 vs 27 Dec deadline mismatch | Summary checked against the original pages |
| Architecture and stack | Proposed options with trade-offs (see DECISIONS.md) | I chose Python/FastAPI and the provider mix |
| Hosting research | Compared free tiers (Render, Oracle, Neon, Upstash, GCP, AWS) from official docs | Cited sources in the chat |
| Provider API details | Looked up current Gemini OpenAI-compat and Anthropic streaming event docs (Context7) | Tests use Anthropic's own published event sequence |
| Gateway, adapters, eval hooks | Wrote the first version of the code | 15 pytest tests; manual curl streaming check; the official OpenAI Python SDK run against the gateway (plain, stream, tools, bad key) |
| Docs | Drafted README, ARCHITECTURE, this log | Compared with the code, sentence by sentence, on 25 and 27 December |

**Not delegated:** choosing the scope and priorities, the provider accounts and keys.

## M2: routing and resilience (21 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Error classes, backoff, breaker design | Proposed the three error groups, jittered backoff and a Redis breaker; alternatives written up in DECISIONS.md (D15–D23) | Design reviewed against the brief's M2 wording |
| Code: executor, breaker, latency, routes | Wrote it | 23 new tests (38 total), including concurrent half-open probes and Redis-down behaviour; live curl demo of chaos, retry, breaker opening |
| Mock failure switches | Added `[mock-a:fail=503]`-style switches so every failure path is testable without real outages | Used by the tests |

## M3: rate limits and budgets (22 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Sliding-window limiter, budgets, admin API | Wrote the code and the alternatives in DECISIONS.md (D24–D31) | 26 new tests (64 total); live test with two gateway processes and a client that hangs up mid-stream |
| Bug: tiny budgets rounded to zero | AI's own mistake (2 decimal places in the budget column) | Caught by a test written before the code was trusted; fixed with 6 decimal places |
| Bug: usage shown as zero when Redis is down | AI's own mistake | Found while fixing a failing test; now answers "unavailable" |

## Model catalogue and provider quirks (22 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Real prices and model rules | Looked them up in the official Anthropic, Google and OpenRouter docs | Sources and date noted in `tomato/catalog.py` |
| Wrong assumptions in AI's earlier code | Found and fixed: guessed prices (9x off), `temperature` sent to Claude, empty replies from hidden thinking, bad requests opening the breaker | 39 new tests (103 total) run the real adapters against a fake network that answers as the docs describe |
| Are the tests any good? | Broke a copy of the code in five ways on purpose | All five were caught |

**Not yet checked:** real calls to Gemini, Anthropic and OpenRouter. That happens on the
server, where the keys are.

## M4 to M8 (23 Dec 2026)

The history shows eight large commits within one and a half hours. These parts were built with AI on 22 and 23 December,
one after the other, and then handed over together. So the times in the history say when something was finished, not how long it took.

## M5: guardrails (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Finding personal details | Wrote the patterns and the tests | A test with random sentences found two leaks that the hand-written cases had missed. The design was changed (D42), then 300,000 random sentences without a leak |
| Banned topics, JSON check with one repair | Wrote them, with alternatives in DECISIONS.md (D45–D47) | 27 tests through the whole gateway; the mock provider repeats what it was told, which shows what a provider would have seen |
| Weakness in AI's earlier code | One request with half a character could switch off all providers for everybody | Reproduced with a script first, then fixed (D48) and covered by tests |
| Outdated rule | Claude Sonnet 5.6 no longer accepts forced tool use; found in the official migration guide | Adapter changed (D50), new test |
| Are the tests any good? | Broke a copy of the code in ten ways | All ten were caught |

## M7: traces, dashboard and admin pages (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Queue, trace worker, reports | Wrote them, with alternatives in DECISIONS.md (D51–D55, D59) | Tests for a crash before confirming, a database that is away, an unreadable note; totals compared with sums added up by hand |
| Control room | Designed and wrote the page (D56–D58) | Clicked through in a real browser by a script: 26 checks, also with hostile input (a team name and a message that contain scripts) |
| Bugs in AI's own page | The team menu jumped to the last team; the address was wrong after leaving an open request; a table view was lost at every refresh | All found by looking at screenshots and by the click-through; fixed |
| How far does it scale? | Filled a practice database with 1 million invented traces and measured | Numbers in D59 |

## M4: semantic cache (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Design against wrong answers | Proposed the five locks (D60); alternatives in DECISIONS.md | 49 tests, most of them about when the cache must NOT answer |
| Embedding service | Looked up the request format in Google's API reference | A pretend service that answers as documented; the real one is tried on the server with `tomato.tools.check` |
| A slow query in AI's own code | 160 ms for 1,000 entries; found by measuring before believing | Rewritten, 3 to 4 ms for up to 20,000 entries |
| Are the tests any good? | Broke a copy of the code in fourteen ways | All fourteen were caught |

## M6: prompt registry and evals (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Registry, A/B test, feedback, eval runner | Wrote them, with alternatives in DECISIONS.md (D66–D71) | 60 tests: promote and go back, five people saving at once, a crash in the middle of a run, a busy model, a changed dataset |
| Bug in AI's own grading | `true` was accepted as the number 1 (a trap in Python) | Found by a test case, fixed |
| Pages for prompts and comparisons | Wrote them | Clicked through by a script in a real browser, also with broken JSON and a refused promotion |
| Are the tests any good? | Broke a copy of the code in twelve ways | Ten were caught at once, two gaps in the tests were closed |

## M8: refund agent (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Loop, tools, pretend shop, money rules | Wrote them, with alternatives in DECISIONS.md (D72–D77) | 39 tests in which a script plays the model, also a tricked, a stupid and an endless one |
| Page to talk to the agent | Wrote it | Used in a real browser, with a pretend AI company that speaks the real formats |
| Are the tests any good? | Broke a copy of the code in twelve ways | Ten were caught at once. One gap was closed (five refunds at the same moment), one line turned out to be useless and was removed |

**Not yet checked:** how well the real models follow the refund rules. The comparison of both
prompt versions runs on the server, where the keys are.

## Protecting the bill, load test (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Looking for ways to waste our money | Found that a public test key could order any model by name and answers of any length | Four fences (D78), 13 tests |
| Load test | Wrote a pretend provider and a test client | The first numbers looked bad because the client itself was slow. Rewritten, measured again, and three real improvements in the gateway |

## MCP server and "ask the platform" (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| MCP server | Looked up the current version of the official library (its main class had been renamed) and wrote five read-only tools | 9 tests over the real protocol, and a connection with the official client through the front door |

## Test login, server script (23 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Test login for judges | Wrote it: may try everything, can't break the demo | Tests for 10 forbidden and 12 allowed actions; clicked through in a browser |
| Script that sets up a server | Wrote it | Checked with shellcheck; its settings part was run here. The containers were imitated: clean installation, only the shipped files, a user without rights, an empty database |

| Rehearsal of the server | Ran the real Compose file with stand-ins for the four boxes from Docker Hub and pretend AI companies | A tour through all 17 features, repeated after restarts; load test in containers: p95 20 ms |

The script was never needed on a real server: we went live on a free host instead (next section).

## A free server, and everything in one container (24 Dec 2026)

| Task | What AI did | How it was checked |
|---|---|---|
| Finding a host without a card | Read the live pages of about 15 providers | I named the services to check and questioned the first answers. AI had wrongly written off Railway the day before ("sleeps"), and corrected itself from Railway's documentation |
| One program for all parts, start script | Wrote them, with alternatives in D87 | 12 new tests (425 total). Container with one core and 512 MB: tour, power cut, each part killed, update, load test |
| Bugs in AI's own start script | Three, see D87 | All found by the ugly cases, not by reading the code |

## The first day with real AI (24 Dec 2026)

I created the accounts and typed the keys and passwords into the host's settings. AI did the other clicks on
the host's website, with my permission.

| Task | What AI did | How it was checked |
|---|---|---|
| Going live | Set up the project on Railway | The tour from D85, on the live server with real Claude and Gemini: 17 of 17 stops, 35 requests, ₹0.56 |
| Is it good, or does it only work? | Sent crowds instead of single questions, and shut off Claude on purpose | It found what no test with pretend companies had shown: 19 of 40 customers got an error in one case, 35 of 300 in another |
| Four repairs (D89 to D92) | Wrote them, tests first | 46 new tests (471 total); then old and new version side by side on the real server: 0 errors in 1,300 streams |
| Wrong turns by AI | Its queue first cut off long answers, because the patience for waiting also covered the answer itself. Its eight connection pools were a trick around a weakness of a library | The first was found when reading the code again, and a test guards it now. The second was replaced by a better library (D93) |
| Does the cache's limit fit? | Wrote 36 pairs of questions in English and Hindi | Real embeddings, real judge: 0 wrong answers, 13 of 16 shortcuts. The limit went from 0.85 to 0.90 (D95) |
| Choosing AI companies | Read the pages of two services that I had suggested | One is a spare now, one was rejected, with reasons (D89) |

## From "it works" to "a team built this" (25 Dec 2026)

I asked for a version that feels as if a team of engineers and product people had made it, and allowed AI to split itself into
several specialists at once.

| Task | What AI did | How it was checked |
|---|---|---|
| Finding what is wrong | Four reviewers read everything with different eyes: an engineer, an attacker, a tester who only used the live site, a product manager who only looked at the pages | More than 70 findings. The serious ones were repeated first, and then became tests |
| The worst ones | A visitor could set another team's budget to 0. Hanging up made expensive requests nearly free. Fallback failed in the middle of a conversation with tools. One nonsense setting shut Claude for everybody | D96 to D107, with a test for each |
| Does the real Gemini do what its page says? | Asked it with a few small requests on the live server (₹0.04 in all) | Seven differences to OpenAI's format. 13 of the new tests fail with the old adapter |
| Shadow traffic, start page, playground, all pages | Three builders at the same time, each in a copy of the project of its own; one lead merged their work | 763 tests, the tour, and a look at every page in light, dark and on a phone |
| Speed | Keys are remembered, Redis is asked once for everybody | Old and new version by turns on the same machine (D113) |
| Professional repository | Checks on every push, a demo without keys, new documents | A reader who had never seen the project compared every sentence with the code: more than 50 corrections. One was a real gap in the program: the refund agent kept phone numbers in its own memory (D106) |
| A look at the live site in the evening, like a judge | Clicked every experiment, with the real companies behind it | Two things that no test had shown. One request waited 68 seconds for a company that said nothing (D114). And the page about the cache said "0 of 4", because the real answers were long, were cut off, and so were never saved (D109). Both are repaired, and tried again with the real companies |

**Wrong turns by AI:**

- A test failed once in a while, and the first idea was "just run it again". The reason was a real mistake: the black marker
  took digits inside 1.3% of all random ids for a phone number (D106).
- The breaker learned to recognise a "sick" company, and the test for it passed. But the test described a case that doesn't
  happen that way: a stream counts as a success when it begins. The gap was found when somebody else explained the code in
  their own words and tried the example (D101).
- Three parts of the program that nobody needed were taken out again (D111).

## The last days (26 and 27 Dec 2026)

I cleaned up the live site as admin, and started the first long comparison and the first long shadow test with real models. The AI
checked with me what they showed.

| Step | What the AI did | Result |
|---|---|---|
| Two versions of the refund prompt, two models, 14 examples | Checked that no answer of a stand-in was counted | Version 2 was right in 27 of 28 answers, version 1 in 10 of 28 |
| The first four pairs of the shadow test | Read the answers, not only the numbers | Two things were wrong. The candidate was sometimes compared with itself (D116). And the example teams had never told the model whose customers it answers, so it wrote letters of complaint (D112) |
| The finished shadow test: "would cost 43% less" | Doubted the headline, and worked out the numbers for each model | Two expensive answers had made up 59% of the cost, and today's answers were better in 13 of 22 pairs. So the model stays. The report now says this by itself (D117) |
| Gemini's older model went silent on the live server, 8 times in one day | Measured the last 1,400 requests, to find out how long a healthy model takes | 5 seconds of patience instead of 10, but 15 for the last model that can help (D118) |
| The second shadow test: Claude Haiku won 14 of 24 pairs for customer support | Read the judge's reasons, and counted the different questions | Only 6 different questions, asked again and again. The report now says so, and the example teams have more questions (D119) |
| "Is the key that everybody can see in the playground a problem?" | Tried on the live site what a visitor's key can change: nothing that belongs to others | No. But the same question for the admin key led to a rule: a short one opens nothing (D115) |
| The whole brief once more, point by point, on the live site | Asked the real models what our tests only ask pretend ones, with thousands of small requests | Everything on the brief's list worked. But two promises of our own did not. An app that asked for 12 tokens got up to 3,391: AI had written "can run a little over the limit" on the second day, and never measured it (D120). And the filter for banned topics refused "Do you deliver to polling stations?" (D121). Both are repaired |

### The jury (27 Dec 2026, afternoon)

I asked for "a judge who has no knowledge of this", and for honest points. Four AI reviewers started from zero, with the brief and the rules of the scoring, and with
nothing else.

| Judge | What it did | Points | What it found |
|---|---|---|---|
| Hidden tests | Wrote its own tests from the brief, with its own pretend companies | 82 of 100 | Budgets don't hold for a crowd. The cache answers another question |
| A stranger | Used only the live page and its addresses | 83 of 100 | A question in English, an answer in Hindi. "Anthropic and Gemini were down, so Gemini answered" |
| The interviewer | Read every file and every document, and compared them | 80 to 88 of 100 in the four criteria | The circuit closes too early. Thirty sentences in the documents that were outdated or promised too much |
| An engineer with bad intentions | Tried to break it, with 36 small programs | 46 of 70 | A disk that a visitor can fill, an answer that freezes everything, a silent database |

**How it was checked:** no finding was believed before it was seen in the code or repeated. For each repair there is a test that fails with the old code. One more fault was found on the
way: the judges had measured 3 and 6 seconds for a silent database, and our own experiment showed up to three minutes for a crowd. The repairs: D122 to D127. What we
left as it is: D128. At the end, ten of the engineer's attack programs ran once more against the repaired version. 60 requests at once: one got through instead of 60.
Empty lines: nobody else waited. Cache: 6 of 6 traps avoided.

**What we learned from it:** all 854 tests came from the same mind as the code. They checked what that mind had thought of. One of them had even written the mistake down as the rule (D123).

