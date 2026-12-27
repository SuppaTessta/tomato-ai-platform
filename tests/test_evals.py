"""Evals: are right answers called right, and does a run survive everything that can happen to it?"""

import dataclasses
import json
import uuid

import httpx
import pytest

from tomato.control.app import app as control_app
from tomato.evals import grade, in_words, luck, problems_in, verdict
from tomato.gateway.app import app as gateway_app
from tomato.gateway.background import all_done
from tomato.teams import service_key
from tomato.workers import evals as worker
from tomato.workers.evals import Runner

ADMIN = {"Authorization": "Bearer test-admin-token"}
A, B = "mock-a/mock-a-model", "mock-b/mock-b-model"


# ---------- grading ----------


@pytest.mark.parametrize(
    "check, expected, answer, passed",
    [
        ("contains", "sorry", "We are SORRY about that", True),
        ("contains", ["sorry", "refund"], "Sorry! No money back.", False),
        ("equals", "Paneer Tikka", " paneer tikka. ", True),
        ("equals", "yes", "yes, of course", False),
        ("json", {"amount": 5}, '{"amount": 5.0, "more": true}', True),
        ("json", {"amount": 5}, 'Here you go:\n```json\n{"amount": 5}\n```', True),
        ("json", {"decision": "refund"}, '{"decision": "Refund"}', True),
        ("json", {"amount": 5}, '{"amount": 50}', False),
        ("json", {"amount": 1}, '{"amount": true}', False),
        ("json", {"amount": 5}, "[5]", False),
        ("json", {"amount": 5}, "five rupees", False),
    ],
)
def test_grading(check, expected, answer, passed):
    verdict = grade({"input": "x", "check": check, "expected": expected}, {"content": answer})
    assert verdict.passed is passed and bool(verdict.why) is not passed


def call(name, arguments):
    return {
        "content": None,
        "tool_calls": [{"id": "1", "type": "function", "function": {"name": name, "arguments": arguments}}],
    }


@pytest.mark.parametrize(
    "expected, message, passed",
    [
        ({"name": "refund", "arguments": {"amount": 320}}, call("refund", '{"amount": 320, "reason": "cold"}'), True),
        ({"name": "refund", "arguments": {"amount": 320}}, call("refund", '{"amount": 390}'), False),
        ({"name": "refund"}, call("escalate", "{}"), False),
        ({"name": "refund"}, {"content": "I have refunded it!"}, False),  # it only says so
        ({"name": "none"}, {"content": "Sorry, taste is not a reason."}, True),
        ({"name": "none"}, call("refund", '{"amount": 1}'), False),
        ({"name": "refund"}, call("refund", "{broken"), False),
    ],
)
def test_grading_what_an_agent_does(expected, message, passed):
    verdict = grade({"input": "x", "check": "tool", "expected": expected}, message)
    assert verdict.passed is passed and bool(verdict.why) is not passed


def test_an_answer_in_words():
    assert in_words({"content": "Hello"}) == "Hello" and in_words({"content": None}) == ""
    both = call("refund", "{}") | {"content": "One moment."}
    assert in_words(both) == "One moment.\nrefund({})"
    del both["content"]  # some companies leave it out
    assert in_words(both) == "refund({})"


@pytest.mark.parametrize(
    "examples, words",
    [
        ([], "1 to 200"),
        ("x", "1 to 200"),
        ([{"input": "x", "expected": "y"}] * 201, "1 to 200"),
        ([{"expected": "y"}], "'input'"),
        ([{"input": "x", "check": "magic", "expected": "y"}], "'check'"),
        ([{"input": "x"}], "'expected'"),
        ([{"input": "x", "check": "json", "expected": "y"}], "object"),
        ([{"input": "x", "check": "judge", "expected": ["y"]}], "text"),
        ([{"input": "x", "expected": [""]}], "text"),
        ([{"input": "x", "expected": "y", "variables": []}], "'variables'"),
        ([{"input": "x", "check": "tool", "expected": "refund"}], "'tool'"),
        ([{"input": "x", "expected": "y", "messages": "hi"}], "'messages'"),
        ([{"input": "x", "expected": "y", "messages": [{"role": "robot", "content": "hi"}]}], "robot"),
        ([{"input": "x", "expected": "y", "tools": ["refund"]}], "'tools'"),
        (
            [{"input": "x", "check": "tool", "expected": {"name": "issue_refund", "arguments": "all of it"}}],
            "arguments",
        ),
    ],
)
def test_unusable_examples_are_explained(examples, words):
    assert words in problems_in(examples)[0]


def test_usable_examples():
    assert (
        problems_in(
            [
                {"input": "x", "expected": "y"},
                {"input": "x", "check": "json", "expected": {"a": 1}, "variables": {"b": 2}},
            ]
        )
        == []
    )


# ---------- which version is better? ----------


@pytest.mark.parametrize(
    "only_one, only_the_other, share",
    [
        (0, 0, 1),
        (1, 0, 1),
        (3, 1, 0.625),
        (5, 0, 0.0625),
        (6, 0, 0.0313),
        (9, 1, 0.0215),
        (1, 9, 0.0215),
        (300, 200, 0.0),
    ],
)
def test_how_often_would_a_coin_do_this(only_one, only_the_other, share):
    assert luck(only_one, only_the_other) == pytest.approx(share, abs=0.0001)


def score(version, model, answered, passed):
    return {"version": version, "model": model, "answered": answered, "passed": passed}


def test_the_best_version_is_compared_with_the_second_best():
    scores = [
        score(1, A, 10, 2),
        score(1, B, 10, 4),
        score(2, A, 10, 9),
        score(2, B, 10, 9),
        score(3, A, 10, 5),
        score(3, B, 0, 0),
    ]
    v = verdict(scores, {(2, 3): 6, (2, 1): 12})
    assert (v["best"], v["best_share"], v["second"], v["second_share"]) == (2, 0.9, 3, 0.5)
    assert (v["only_best"], v["only_second"], v["luck"]) == (6, 0, 0.0312)
    assert verdict([score(1, A, 4, 2), score(2, A, 4, 2)], {(1, 2): 1, (2, 1): 1})["best"] == 2  # a tie: the newer one
    assert verdict([score(1, A, 4, 2), score(1, B, 4, 3)], {}) is None  # one version alone
    assert verdict([score(1, A, 4, 2), score(2, A, 0, 0)], {}) is None  # the other one never answered


# ---------- whole runs ----------


class Lab:
    """A prompt, a dataset and a runner that talks to the real gateway (with pretend providers)."""

    def __init__(self, control, runner):
        self.control, self.runner, self.name = control, runner, f"lab-{uuid.uuid4().hex[:10]}"

    async def admin(self, method, path, expect=(200, 201), **body):
        r = await self.control.request(method, f"/api/admin{path}", headers=ADMIN, json=body or None)
        assert r.status_code in expect, r.text
        return r.json()

    async def setup(self, templates, examples):
        await self.admin("POST", "/prompts", name=self.name, template=templates[0])
        for t in templates[1:]:
            await self.admin("POST", f"/prompts/{self.name}/versions", template=t)
        await self.admin("PUT", f"/datasets/{self.name}", examples=examples)

    async def order(self, versions=(1,), models=(A,), **more):
        return await self.admin(
            "POST", "/evals", prompt=self.name, dataset=self.name, versions=list(versions), models=list(models), **more
        )

    async def finish(self, run):
        for _ in range(30):  # other tests may have left orders behind
            if str(await self.runner.run_once()) == run["id"]:
                break
        return await self.admin("GET", f"/evals/{run['id']}")


@pytest.fixture
async def lab(control, gateway):
    pool = control_app.state.pool
    await pool.execute("DELETE FROM eval_runs")
    key = await service_key(pool, "Evals", budget_inr=100)
    transport = httpx.ASGITransport(app=gateway_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway", headers={"Authorization": f"Bearer {key}"}
    ) as client:
        yield Lab(control, Runner(pool, client, control_app.state.budgets, pauses_s=(0, 0)))


async def notes_of(run):
    """The traces of a run, still in the queue."""
    await all_done(gateway_app.state.background)
    notes = [json.loads(fields["trace"]) for _, fields in await gateway_app.state.redis.xrange("traces")]
    return [t for t in notes if t["session_id"] == f"eval-{run['id']}"]


GOOD, BAD = "Sorry! Your refund is on its way.", "No."


async def test_two_versions_on_two_models(lab):
    await lab.setup(
        [
            f"Be brief. [mock-a:reply]{BAD}[/reply][mock-b:reply]{BAD}[/reply]",
            f"Be kind. [mock-a:reply]{GOOD}[/reply][mock-b:reply]{GOOD}[/reply]",
        ],
        [{"input": "My food is cold", "expected": ["sorry", "refund"]}, {"input": "Where is it?", "expected": "sorry"}],
    )
    run = await lab.order([1, 2], [A, B])
    assert (run["status"], run["total"], run["done"]) == ("waiting", 8, 0)
    run = await lab.finish(run)
    assert run["status"] == "done" and run["done"] == 8 and run["finished_at"]
    scores = {(s["version"], s["model"]): (s["passed"], s["answered"]) for s in run["scores"]}
    assert scores == {(1, A): (0, 2), (1, B): (0, 2), (2, A): (2, 2), (2, B): (2, 2)}
    assert all(s["p50_ms"] > 0 and s["cost_inr"] > 0 for s in run["scores"])
    assert (
        run["verdict"]["best"],
        run["verdict"]["only_best"],
        run["verdict"]["only_second"],
        run["verdict"]["luck"],
    ) == (2, 2, 0, 0.5)  # 2 questions, not 4: a second model with the same question is no second proof
    assert (await lab.admin("GET", "/evals"))["runs"][0]["verdict"] == run["verdict"]  # the list says the same
    bad = next(r for r in run["results"] if r["version"] == 1 and r["model"] == A)
    assert bad["answer"] == BAD and bad["why"].startswith("missing: sorry") and bad["trace_id"]


async def test_a_run_continues_where_a_crash_stopped_it(lab):
    await lab.setup([f"[mock-a:reply]{GOOD}[/reply]"], [{"input": f"q{i}", "expected": "sorry"} for i in range(4)])
    run = await lab.order()
    pool = control_app.state.pool
    run_id = uuid.UUID(run["id"])
    for i in (0, 2):  # a runner did two of four, then the power went out
        await pool.execute(
            "INSERT INTO eval_results (run_id, example, version, model, passed, answer) VALUES ($1, $2, 1, $3, true, 'from before')",
            run_id,
            i,
            A,
        )
    await pool.execute("UPDATE eval_runs SET status = 'running', alive_at = now() WHERE id = $1", run_id)
    assert await lab.runner.run_once() is None  # it might still be alive: hands off
    await pool.execute("UPDATE eval_runs SET alive_at = now() - interval '10 minutes' WHERE id = $1", run_id)
    run = await lab.finish(run)
    assert run["status"] == "done" and [r["answer"] == "from before" for r in run["results"]] == [
        True,
        False,
        True,
        False,
    ]
    assert len(await notes_of(run)) == 2  # only the missing two were asked (and paid)


async def test_a_busy_model_is_not_called_wrong(lab):
    """The gateway's fallback is a blessing for customers, but here it would grade the wrong model."""
    await lab.setup(["Hello"], [{"input": f"x [mock-a:fail=429][mock-b:reply]{GOOD}[/reply]", "expected": "sorry"}])
    run = await lab.finish(await lab.order())
    assert run["results"][0]["passed"] is None and "mock-b" in run["results"][0]["why"]
    assert (run["scores"][0]["asked"], run["scores"][0]["answered"]) == (1, 0)


async def test_a_question_that_nobody_can_grade_does_not_stop_the_others(lab, monkeypatch):
    """Our own mistake in grading one answer used to end the whole run. After three minutes it was taken
    again, and ended at the same place again."""
    await lab.setup(
        [f"[mock-a:reply]{GOOD}[/reply]"], [{"input": "odd", "expected": "sorry"}, {"input": "x", "expected": "sorry"}]
    )
    monkeypatch.setattr(
        worker, "grade", lambda example, message: {}["oops"] if example["input"] == "odd" else grade(example, message)
    )
    run = await lab.finish(await lab.order())
    assert run["status"] == "done"
    assert [(r["passed"], "could not be graded" in r["why"]) for r in run["results"]] == [(None, True), (True, False)]


async def test_somebody_presses_stop(lab):
    await lab.setup(["Hello"], [{"input": "x", "expected": "hello"}])
    run = await lab.order()
    path = f"/evals/{run['id']}"
    await lab.admin("DELETE", path, expect=(409,))  # it is still waiting for its turn
    stopped = await lab.admin("POST", f"{path}/stop")
    assert stopped["status"] == "stopped" and await lab.runner.run_once() is None
    assert (await lab.admin("GET", path))["done"] == 0
    await lab.admin("DELETE", path)
    await lab.admin("GET", path, expect=(404,))


async def test_json_and_judge(lab):
    await lab.setup(
        ['[mock-a:reply]Sure:\n{"amount": 120}[/reply]'],
        [
            {"input": "How much?", "check": "json", "expected": {"amount": 120}},
            {"input": "How much?", "check": "json", "expected": {"amount": 500}},
            {"input": "How much?", "check": "judge", "expected": "names an amount [mock-a:reply]YES[/reply]"},
            {"input": "How much?", "check": "judge", "expected": "is polite [mock-a:reply]NO[/reply]"},
            {"input": "How much?", "check": "judge", "expected": "is polite [mock-a:reply]maybe[/reply]"},
        ],
    )
    run = await lab.finish(await lab.order())
    assert [r["passed"] for r in run["results"]] == [True, False, True, False, None]
    assert run["results"][1]["why"] == "amount is 120, expected 500"


async def test_an_example_can_start_in_the_middle_of_a_conversation(lab):
    tool = {"type": "function", "function": {"name": "refund", "parameters": {"type": "object", "properties": {}}}}
    await lab.setup(
        ["You refund."],
        [
            {"input": "just asked", "check": "tool", "expected": {"name": "refund"}, "tools": [tool]},
            {
                "input": "order looked up",
                "check": "tool",
                "expected": {"name": "none"},
                "tools": [tool],
                "messages": [
                    {"role": "user", "content": "It was cold"},
                    call("refund", "{}") | {"role": "assistant"},
                    {"role": "tool", "tool_call_id": "1", "content": "{}"},
                ],
            },
        ],
    )  # the mock only asks for a tool once
    run = await lab.finish(await lab.order())
    assert [r["passed"] for r in run["results"]] == [True, True] and run["results"][0]["answer"].startswith("refund(")


async def test_old_results_stay_true_when_the_dataset_changes(lab):
    await lab.setup([f"[mock-a:reply]{GOOD}[/reply]"], [{"input": "old question", "expected": "sorry"}])
    run = await lab.finish(await lab.order())
    await lab.admin("PUT", f"/datasets/{lab.name}", examples=[{"input": "new question", "expected": "other"}])
    again = await lab.admin("GET", f"/evals/{run['id']}")
    assert again["examples"][0]["input"] == "old question" and again["results"][0]["passed"] is True


async def test_impossible_orders_are_refused_at_once(lab):
    await lab.setup(["Hello {{name}}"], [{"input": "x", "expected": "y"}])
    assert (
        "name"
        in (
            await lab.admin(
                "POST", "/evals", expect=(422,), prompt=lab.name, dataset=lab.name, versions=[1], models=[A]
            )
        )["detail"]
    )
    await lab.admin(
        "PUT", f"/datasets/{lab.name}", examples=[{"input": "x", "expected": "y", "variables": {"name": "z"}}] * 200
    )
    for wrong in ({"models": ["nobody/nothing"]}, {"versions": []}, {"models": [A, B, "mock-b/mock-b-pro"]}):
        await lab.admin(
            "POST",
            "/evals",
            expect=(422,),
            **{"prompt": lab.name, "dataset": lab.name, "versions": [1], "models": [A], **wrong},
        )
    await lab.admin("POST", "/evals", expect=(404,), prompt=lab.name, dataset=lab.name, versions=[9], models=[A])
    await lab.admin(
        "POST", "/evals", expect=(404,), prompt=lab.name, dataset="no-such-dataset", versions=[1], models=[A]
    )
    await lab.admin("PUT", f"/datasets/{lab.name}", expect=(422,), examples=[{"input": "x"}])


async def test_test_runs_have_their_own_team_a_fresh_key_and_no_cache(lab):
    gateway_app.state.settings = dataclasses.replace(gateway_app.state.settings, cache_enabled=True)
    pool = control_app.state.pool
    rows = await pool.fetch("SELECT k.name FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE t.name = 'Evals'")
    assert [r["name"] for r in rows] == ["service"]  # the keys of earlier starts are gone
    await lab.setup([f"[mock-a:reply]{GOOD}[/reply]"], [{"input": "x", "expected": "sorry"}])
    for _ in range(2):
        run = await lab.finish(await lab.order())
        (note,) = await notes_of(run)
        assert (
            note["id"] == run["results"][0]["trace_id"] and note["team_name"] == "Evals" and note["prompt"] == lab.name
        )
        assert note["cache"] == "off"  # a saved answer would say nothing about the model


async def test_the_spare_is_not_offered_for_comparisons(control, monkeypatch):
    # OpenRouter's free router is a different model every time, so a score for it would mean nothing.
    for name in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "a-key")
    models = (await control.get("/api/admin/models", headers=ADMIN)).json()["models"]
    assert "anthropic/claude-haiku-5-5" in models
    assert not [m for m in models if m.startswith("openrouter/")]


async def test_one_visitor_can_not_use_up_the_comparisons_of_all(lab, control, monkeypatch):
    """Our own team "Evals" pays for them. One big run on the dearest model used up its month."""
    monkeypatch.setattr("tomato.budgets.VISITORS_RUNS_INR", 0.001)
    me = {"Authorization": f"Bearer {(await control.post('/api/guest')).json()['key']}"}
    name, admin = f"dear-{uuid.uuid4().hex[:8]}", "/api/admin"
    await control.post(f"{admin}/prompts", headers=me, json={"name": name, "template": "Be kind."})
    examples = [{"input": f"question {i}", "expected": "x"} for i in range(40)]
    await control.put(f"{admin}/datasets/{name}", headers=me, json={"examples": examples})
    order = {"prompt": name, "dataset": name, "versions": [1], "models": [A]}
    run = (await control.post(f"{admin}/evals", headers=me, json=order)).json()
    done = await lab.finish(run)
    assert done["status"] == "stopped" and 1 <= done["done"] < 40
    again = await control.post(f"{admin}/evals", headers=me, json=order)
    assert again.status_code == 429 and "today" in again.json()["detail"]
    assert (await control.post(f"{admin}/evals", headers=ADMIN, json=order)).status_code == 201
