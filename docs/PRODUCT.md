# The product in one page

What the platform is for, how we know that it helps, and what we left out.

## What hurt, and what we wanted instead

| What hurt at Tomato | What we wanted | How we see it | Where it stands |
|---|---|---|---|
| The bill was a surprise | Every rupee belongs to a team, and every team has an end to its budget | Overview: "What will this month cost?", "Who is close to a limit?" | Counted with the AI companies' own numbers. A request sets its price aside before it is sent, so also a crowd stops close to the limit. The forecast is there from the first day |
| One company's outage stopped customer support for 3 hours | Customers get their answer from somebody else | Overview: "came from a second model after the first one failed" | The next company answers in the same request. With a free Gemini key only about 30 times a minute, see below |
| Nobody knew which prompt was live | One look, and one click to go back | Prompts: "What was live when?" | Every change with time and name. Going back takes a second, without a deployment |
| Phone numbers stood in the logs | No personal details at AI companies or in logs | Requests: "Details hidden" | Phone, email, Aadhaar, PAN and card numbers, also in Hindi and Bengali digits. Names and addresses not yet |

And one promise to the 40 teams, because nobody uses a platform that is in the way: **two lines to change, and no waiting.** The
address and the key are the two lines. The gateway's own work adds 7 ms (p95, on a test machine) to an answer that takes a second. One thing
does cost time, and only teams that want it pay for it: with banned topics, a small model reads each new message first, for about half a second.

## How 40 teams move over

1. **Customer support first.** They had the three hours of outage, so they gain the most, and they know why they are doing it.
2. **Two lines, in a test environment.** The team gets a key and a budget from its own last bill, plus a quarter. For a week, nothing else changes: the
   route is pinned to the model that they use today.
3. **Then the gateway may choose.** A shadow test shows on real requests whether a cheaper model is good enough.
4. **The old key is switched off when the team has moved,** not before and not much later. Only then is the bill complete, and no phone number can
   take the old way.
5. **Two or three teams a week.** Whoever has special wishes (another company, another region) comes last, when we know more.

## Who comes with which question

| Who | Asks | Finds it |
|---|---|---|
| A developer in a product team | How do I start? What went wrong with this request? | [Playground](https://tomato-ai-platform-production.up.railway.app/#playground/phone), the story of every request |
| The one who writes prompts | Is version 2 really better? | Comparisons: who won, and how sure that is |
| The one who pays | Where will the month end? | [Overview](https://tomato-ai-platform-production.up.railway.app/#overview) |
| The one who is called at night | Is it us or the AI company? | Overview, and the [runbook](RUNBOOK.md) |
| The one who chooses models | What would change if support used a cheaper model? | [Shadow tests](https://tomato-ai-platform-production.up.railway.app/#shadows), without risk for a customer |

## Left out on purpose

- **A login with names and passwords.** A company has one already (Google, Microsoft). Until then a key says who you are.
- **More AI companies.** Two real ones and a spare show how it works. A third one that speaks OpenAI's format is a few lines in
  `config.py` and `catalog.py`.
- **A chat page for customers.** The teams build those. We are the counter behind them.
- **Clever routing by the content of a question** ("easy ones to the small model"). It needs another model to decide, costs time in every
  request, and nobody can explain afterwards why a question went where it went. Named routes do the same, visibly.

## What we would do next, in this order

1. **Knock before it hurts:** a message to the team when 80% of its budget is used or an AI company goes down. Today somebody has to look.
2. **A paid key for the second company.** Our fallback is only as good as the allowance behind it.
3. **Hourly sums** for the long reports, before there are a million records ([why](../ARCHITECTURE.md#what-breaks-first-at-ten-times-the-traffic)).
4. **Names and addresses** as personal details, with a small model on our own server, so that no text leaves the house for it.
5. **From shadow test to change with one click:** 10% of the traffic, then 50%, then all, and back by itself if errors rise.
