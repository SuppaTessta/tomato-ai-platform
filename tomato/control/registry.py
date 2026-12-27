"""Prompts, datasets and eval runs: the admin side of M6.

The usual way of a change:  write version 2  ->  compare it with version 1 on examples  ->
(try it on 10% of the real conversations)  ->  make it live. Going back is the same last step.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from tomato import evals, prompts
from tomato.budgets import VISITORS_RUNS_INR, rupees
from tomato.control.access import ADMINS, PLATFORM, check_access, may_change, must_own, not_too_often

router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])

MAX_QUESTIONS = 500  # examples x versions x models in one run
MAX_DATASET = 200_000  # characters
MAX_VERSIONS = 100  # of one prompt
VISITORS_ROOM = 30_000_000  # bytes for everything that all visitors have saved here. A full disk stops Postgres
# What other visitors have made is left out of the lists unless somebody asks for it: it would bury the real things.
# $1: show it all the same, $2: the caller.
_KNOWN = f"($1 OR owner IN ('{ADMINS}', '{PLATFORM}', $2))"
_VISITORS = f"NOT IN ('{ADMINS}', '{PLATFORM}')"


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VersionIn(Form):
    template: str = Field(min_length=1, max_length=50_000)
    note: str = Field(default="", max_length=300)


class PromptIn(VersionIn):
    name: str = Field(pattern=prompts.NAME)
    description: str = Field(default="", max_length=300)


class CopyIn(Form):
    name: str = Field(pattern=prompts.NAME)


class LiveIn(Form):
    version: int
    force: bool = False


class TestIn(Form):
    version: int
    percent: int = Field(ge=0, le=100)


class DatasetIn(Form):
    description: str = Field(default="", max_length=300)
    examples: list[dict[str, Any]]


class RunIn(Form):
    prompt: str
    dataset: str
    versions: list[int] = Field(min_length=1, max_length=4)
    models: list[str] = Field(min_length=1, max_length=4)


async def _is_there_room(request: Request) -> None:
    """Anybody on the internet can be a visitor and save things. Without this, one of them filled the disk in
    eight seconds, and Postgres did not start again. pg_column_size: how much it takes on the disk."""
    if request.state.caller.role != "visitor":
        return
    used = await request.app.state.pool.fetchval(
        f"""SELECT (SELECT coalesce(sum(pg_column_size(examples)), 0) FROM datasets WHERE owner {_VISITORS})
                 + (SELECT coalesce(sum(pg_column_size(examples)), 0) FROM eval_runs WHERE owner {_VISITORS})
                 + (SELECT coalesce(sum(pg_column_size(template)), 0) FROM prompt_versions v
                    JOIN prompts p ON p.name = v.prompt WHERE p.owner {_VISITORS})"""
    )
    if used > VISITORS_ROOM:
        raise HTTPException(507, "The room for things that visitors save here is full. Please tell us.")


# ---------- prompts ----------


async def _prompt(pool: asyncpg.Pool, name: str) -> asyncpg.Record:
    row = await pool.fetchrow("SELECT * FROM prompts WHERE name = $1", name)
    if row is None:
        raise HTTPException(404, "No such prompt.")
    return row


async def _prompt_to_change(request: Request, name: str) -> asyncpg.Record:
    prompt = await _prompt(request.app.state.pool, name)
    must_own(request, prompt["owner"], name)
    return prompt


async def _template(pool: asyncpg.Pool, name: str, version: int) -> str:
    text = await pool.fetchval("SELECT template FROM prompt_versions WHERE prompt = $1 AND version = $2", name, version)
    if text is None:
        raise HTTPException(404, f"'{name}' has no version {version}.")
    return text


@router.get("/prompts")
async def list_prompts(request: Request, strangers: bool = False):
    rows = await request.app.state.pool.fetch(
        f"""SELECT p.*, count(v.version) AS versions,
                  (SELECT max(live_at) FROM prompt_history h WHERE h.prompt = p.name) AS live_since
           FROM prompts p JOIN prompt_versions v ON v.prompt = p.name WHERE {_KNOWN} GROUP BY p.name ORDER BY p.name""",
        strangers,
        request.state.caller.name,
    )
    return {"prompts": [{**dict(r), "locked": not may_change(request, r["owner"])} for r in rows]}


async def _note_live(request: Request, conn: Any, name: str, version: int) -> None:
    await conn.execute(
        "INSERT INTO prompt_history (prompt, version, who) VALUES ($1, $2, $3)",
        name,
        version,
        request.state.caller.name,
    )


@router.post("/prompts", status_code=201)
async def create_prompt(request: Request, body: PromptIn):
    await _is_there_room(request)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        try:
            await conn.execute(
                "INSERT INTO prompts (name, description, live_version, owner) VALUES ($1, $2, 1, $3)",
                body.name,
                body.description,
                request.state.caller.name,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "A prompt with this name already exists.") from None
        await conn.execute(
            "INSERT INTO prompt_versions (prompt, version, template, note) VALUES ($1, 1, $2, $3)",
            body.name,
            body.template,
            body.note,
        )
        await _note_live(request, conn, body.name, 1)
    return await get_prompt(request, body.name)


@router.get("/prompts/{name}")
async def get_prompt(request: Request, name: str):
    pool = request.app.state.pool
    p = await _prompt(pool, name)
    versions = await pool.fetch(
        "SELECT version, template, note, created_at FROM prompt_versions WHERE prompt = $1 ORDER BY version DESC", name
    )
    history = await pool.fetch(
        "SELECT version, live_at, who FROM prompt_history WHERE prompt = $1 ORDER BY id DESC LIMIT 20", name
    )
    return {
        **dict(p),
        "versions": [{**dict(v), "variables": prompts.variables_in(v["template"])} for v in versions],
        "history": [dict(h) for h in history],
        "locked": not may_change(request, p["owner"]),
    }


@router.post("/prompts/{name}/copy", status_code=201)
async def copy_prompt(request: Request, name: str, body: CopyIn):
    """A copy of one's own, with all versions. So everybody can change and promote something real
    without touching the original."""
    await _is_there_room(request)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        try:
            copied = await conn.fetchval(
                """INSERT INTO prompts (name, description, live_version, owner, copied_from)
                   SELECT $2, description, live_version, $3, name FROM prompts WHERE name = $1 RETURNING live_version""",
                name,
                body.name,
                request.state.caller.name,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "A prompt with this name already exists.") from None
        if copied is None:
            raise HTTPException(404, "No such prompt.")
        await conn.execute(
            """INSERT INTO prompt_versions (prompt, version, template, note)
               SELECT $2, version, template, note FROM prompt_versions WHERE prompt = $1""",
            name,
            body.name,
        )
        await _note_live(request, conn, body.name, copied)
    return await get_prompt(request, body.name)


@router.delete("/prompts/{name}")
async def delete_prompt(request: Request, name: str):
    await _prompt_to_change(request, name)
    await request.app.state.pool.execute("DELETE FROM prompts WHERE name = $1", name)
    return {"deleted": name}


@router.post("/prompts/{name}/versions", status_code=201)
async def add_version(request: Request, name: str, body: VersionIn):
    """A new version is not live. Existing versions are never changed."""
    await _prompt_to_change(request, name)
    await _is_there_room(request)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        # FOR UPDATE: two people saving at the same time get two different numbers.
        await conn.execute("SELECT 1 FROM prompts WHERE name = $1 FOR UPDATE", name)
        version = await conn.fetchval(
            """INSERT INTO prompt_versions (prompt, version, template, note)
               SELECT $1, max(version) + 1, $2, $3 FROM prompt_versions WHERE prompt = $1 RETURNING version""",
            name,
            body.template,
            body.note,
        )
        if version > MAX_VERSIONS:  # an exception ends the transaction, and nothing is saved
            raise HTTPException(409, f"A prompt can have {MAX_VERSIONS} versions. Please begin a new one.")
    return {"version": version, "variables": prompts.variables_in(body.template)}


async def _refuse_new_variables(pool: asyncpg.Pool, p: asyncpg.Record, version: int) -> None:
    """Apps send the variables that the live version needs. If a new version needs one more, every
    request would fail the moment it goes live."""
    known = prompts.variables_in(await _template(pool, p["name"], p["live_version"]))
    new = [v for v in prompts.variables_in(await _template(pool, p["name"], version)) if v not in known]
    if new:
        raise HTTPException(
            409,
            f"Version {version} needs a value for {', '.join(new)}, the live version {p['live_version']} does not. "
            "Apps that don't send it yet would get errors.",
        )


@router.post("/prompts/{name}/live")
async def make_live(request: Request, name: str, body: LiveIn):
    """Promote, or go back. Counts from the very next request on. `force`: also if the version needs a new variable."""
    pool = request.app.state.pool
    p = await _prompt_to_change(request, name)
    await _template(pool, name, body.version)
    if not body.force:
        await _refuse_new_variables(pool, p, body.version)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            """UPDATE prompts SET live_version = $2,
                      test_version = NULLIF(test_version, $2),
                      test_percent = CASE WHEN test_version = $2 THEN 0 ELSE test_percent END
               WHERE name = $1""",
            name,
            body.version,
        )
        await _note_live(request, conn, name, body.version)
    return await get_prompt(request, name)


@router.post("/prompts/{name}/test")
async def ab_test(request: Request, name: str, body: TestIn):
    """Give a version to some of the conversations. percent = 0 ends the test."""
    pool = request.app.state.pool
    p = await _prompt_to_change(request, name)
    if body.percent:
        if body.version == p["live_version"]:
            raise HTTPException(422, "This version is live already.")
        await _refuse_new_variables(pool, p, body.version)
    await pool.execute(
        "UPDATE prompts SET test_version = $2, test_percent = $3 WHERE name = $1",
        name,
        body.version if body.percent else None,
        body.percent,
    )
    return await get_prompt(request, name)


@router.get("/prompts/{name}/results")
async def online_results(request: Request, name: str, hours: int = 168):
    """How each version does with real users. Test runs of the eval team don't count."""
    rows = await request.app.state.pool.fetch(
        """SELECT x.prompt_version AS version, count(*) AS requests,
                  count(*) FILTER (WHERE x.status >= 500) AS errors,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY x.latency_ms) FILTER (WHERE x.status < 400) AS p50_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY x.latency_ms) FILTER (WHERE x.status < 400) AS p95_ms,
                  avg(x.cost_inr)::float8 AS cost_inr,
                  count(*) FILTER (WHERE f.good) AS thumbs_up, count(*) FILTER (WHERE NOT f.good) AS thumbs_down
           FROM traces x LEFT JOIN feedback f ON f.trace_id = x.id AND f.team_id = x.team_id
           WHERE x.prompt = $1 AND x.created_at > now() - $2::interval AND x.team_name <> 'Evals'
           GROUP BY 1 ORDER BY 1 DESC""",
        name,
        timedelta(hours=max(1, min(hours, 24 * 60))),
    )
    return {"versions": [dict(r) for r in rows]}


# ---------- datasets ----------


@router.get("/datasets")
async def list_datasets(request: Request, strangers: bool = False):
    rows = await request.app.state.pool.fetch(
        f"SELECT name, description, jsonb_array_length(examples) AS size, updated_at, owner FROM datasets WHERE {_KNOWN} ORDER BY name",
        strangers,
        request.state.caller.name,
    )
    return {"datasets": [{**dict(r), "locked": not may_change(request, r["owner"])} for r in rows]}


@router.get("/datasets/{name}")
async def get_dataset(request: Request, name: str):
    row = await request.app.state.pool.fetchrow("SELECT * FROM datasets WHERE name = $1", name)
    if row is None:
        raise HTTPException(404, "No such dataset.")
    return {**dict(row), "examples": json.loads(row["examples"]), "locked": not may_change(request, row["owner"])}


@router.delete("/datasets/{name}")
async def delete_dataset(request: Request, name: str):
    must_own(request, (await get_dataset(request, name))["owner"], name)
    await request.app.state.pool.execute("DELETE FROM datasets WHERE name = $1", name)
    return {"deleted": name}


@router.put("/datasets/{name}")
async def save_dataset(request: Request, name: str, body: DatasetIn):
    pool, me = request.app.state.pool, request.state.caller.name
    must_own(request, await pool.fetchval("SELECT owner FROM datasets WHERE name = $1", name) or me, name)
    if not prompts.is_name(name):
        raise HTTPException(422, "Use small letters, digits, dots and dashes for the name.")
    if problems := evals.problems_in(body.examples):
        raise HTTPException(422, "; ".join(problems[:5]))
    examples = json.dumps(body.examples)
    if len(examples) > MAX_DATASET:
        raise HTTPException(413, f"These examples have {len(examples):,} characters, {MAX_DATASET:,} are allowed.")
    await _is_there_room(request)
    await pool.execute(
        """INSERT INTO datasets (name, description, examples, owner) VALUES ($1, $2, $3, $4)
           ON CONFLICT (name) DO UPDATE SET description = $2, examples = $3, updated_at = now()""",
        name,
        body.description,
        examples,
        me,
    )
    return await get_dataset(request, name)


# ---------- eval runs ----------


@router.get("/models")
async def list_models(request: Request):
    # Without the spare: it is a different model every time, so its score would mean nothing.
    return {
        "models": [
            f"{p.name}/{m.name}" for p in request.app.state.settings.providers() for m in p.models if not m.spare
        ]
    }


@router.post("/evals", status_code=201)
async def start_run(request: Request, body: RunIn):
    pool = request.app.state.pool
    await _prompt(pool, body.prompt)
    examples = (await get_dataset(request, body.dataset))["examples"]
    versions, models = sorted(set(body.versions)), list(dict.fromkeys(body.models))
    unknown = set(models) - set((await list_models(request))["models"])
    if unknown:
        raise HTTPException(422, f"Unknown models: {', '.join(sorted(unknown))}")
    if len(examples) * len(versions) * len(models) > MAX_QUESTIONS:
        raise HTTPException(
            422, f"That would be more than {MAX_QUESTIONS} questions. Use fewer versions, models or examples."
        )
    for version in versions:  # better a clear "no" now than a run full of errors
        needed = prompts.variables_in(await _template(pool, body.prompt, version))
        for i, example in enumerate(examples, 1):
            if missing := [v for v in needed if v not in example.get("variables", {})]:
                raise HTTPException(
                    422, f"Example {i} has no value for {', '.join(missing)}, which version {version} needs."
                )
    await not_too_often(request, "comparisons", 10)
    await _is_there_room(request)
    caller = request.state.caller
    if caller.role == "visitor" and await request.app.state.budgets.no_more_runs(caller.name):
        raise HTTPException(
            429, f"Your comparisons have cost {rupees(VISITORS_RUNS_INR)} today. That is what we pay for one visitor."
        )
    run_id = await pool.fetchval(
        "INSERT INTO eval_runs (prompt, dataset, versions, models, examples, owner) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        body.prompt,
        body.dataset,
        versions,
        models,
        json.dumps(examples),
        request.state.caller.name,
    )
    return await get_run(request, run_id)


_SCORES = """SELECT version, model, count(*) AS asked, count(passed) AS answered, count(*) FILTER (WHERE passed) AS passed,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms, avg(cost_inr)::float8 AS cost_inr
             FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY version, model"""
# In how many questions was one version better than another one? Two models with the same question are no two proofs, so
# a question counts once: for the version that was right on more of the models.
_DUELS = """SELECT winner, loser, count(*) AS n FROM (
              SELECT a.example, a.version AS winner, b.version AS loser FROM eval_results a
              JOIN eval_results b ON (b.run_id, b.example, b.model) = (a.run_id, a.example, a.model)
              WHERE a.run_id = $1 AND a.passed IS NOT NULL AND b.passed IS NOT NULL
              GROUP BY 1, 2, 3 HAVING sum(a.passed::int) > sum(b.passed::int)) AS won GROUP BY 1, 2"""


async def _run_view(request: Request, run: asyncpg.Record) -> dict[str, Any]:
    pool = request.app.state.pool
    scores = [dict(s) for s in await pool.fetch(_SCORES, run["id"])]
    duels = {(d["winner"], d["loser"]): d["n"] for d in await pool.fetch(_DUELS, run["id"])}
    total = run["size"] * len(run["versions"]) * len(run["models"])
    return {
        "id": str(run["id"]),
        "owner": run["owner"],
        "prompt": run["prompt"],
        "dataset": run["dataset"],
        "versions": run["versions"],
        "models": run["models"],
        "status": run["status"],
        "created_at": run["created_at"],
        "finished_at": run["finished_at"],
        "total": total,
        "done": sum(s["asked"] for s in scores),
        "scores": scores,
        "verdict": evals.verdict(scores, duels),
        "locked": not may_change(request, run["owner"]),
    }


@router.get("/evals")
async def list_runs(request: Request, prompt: str | None = None, strangers: bool = False):
    runs = await request.app.state.pool.fetch(
        f"""SELECT *, jsonb_array_length(examples) AS size FROM eval_runs WHERE ($3::text IS NULL OR prompt = $3) AND {_KNOWN}
           ORDER BY created_at DESC LIMIT 20""",
        strangers,
        request.state.caller.name,
        prompt,
    )
    return {"runs": [await _run_view(request, r) for r in runs]}


@router.get("/evals/{run_id}")
async def get_run(request: Request, run_id: UUID):
    """The scores, and every single answer, so that nobody has to believe a percentage."""
    pool = request.app.state.pool
    run = await pool.fetchrow("SELECT *, jsonb_array_length(examples) AS size FROM eval_runs WHERE id = $1", run_id)
    if run is None:
        raise HTTPException(404, "No such run.")
    results = await pool.fetch(
        """SELECT example, version, model, passed, why, answer, latency_ms, cost_inr::float8 AS cost_inr, trace_id
           FROM eval_results WHERE run_id = $1 ORDER BY example, version, model""",
        run_id,
    )
    return {
        **await _run_view(request, run),
        "examples": json.loads(run["examples"]),
        "results": [dict(r) for r in results],
    }


@router.post("/evals/{run_id}/stop")
async def stop_run(request: Request, run_id: UUID):
    run = await get_run(request, run_id)
    must_own(request, run["owner"], f"comparison of {run['prompt']}")
    await request.app.state.pool.execute(
        "UPDATE eval_runs SET status = 'stopped', finished_at = now() WHERE id = $1 AND status IN ('waiting', 'running')",
        run_id,
    )
    return await get_run(request, run_id)


@router.delete("/evals/{run_id}")
async def delete_run(request: Request, run_id: UUID):
    run = await get_run(request, run_id)
    must_own(request, run["owner"], f"comparison of {run['prompt']}")
    if run["status"] in ("waiting", "running"):
        raise HTTPException(409, "This comparison is still running. Stop it first.")
    await request.app.state.pool.execute("DELETE FROM eval_runs WHERE id = $1", run_id)  # its answers go with it
    return {"deleted": run_id}
