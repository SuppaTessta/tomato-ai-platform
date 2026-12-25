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
from tomato.control.access import (
    OWN_DATASETS,
    OWN_PROMPTS,
    check_access,
    hands_off,
    is_locked,
)

router = APIRouter(prefix="/api/admin", dependencies=[Depends(check_access)])

MAX_QUESTIONS = 500              # examples x versions x models in one run


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VersionIn(Form):
    template: str = Field(min_length=1, max_length=50_000)
    note: str = Field(default="", max_length=300)


class PromptIn(VersionIn):
    name: str = Field(pattern=prompts.NAME)
    description: str = Field(default="", max_length=300)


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


# ---------- prompts ----------

async def _prompt(pool: asyncpg.Pool, name: str) -> asyncpg.Record:
    row = await pool.fetchrow("SELECT * FROM prompts WHERE name = $1", name)
    if row is None:
        raise HTTPException(404, "No such prompt.")
    return row


async def _template(pool: asyncpg.Pool, name: str, version: int) -> str:
    text = await pool.fetchval("SELECT template FROM prompt_versions WHERE prompt = $1 AND version = $2", name, version)
    if text is None:
        raise HTTPException(404, f"'{name}' has no version {version}.")
    return text


@router.get("/prompts")
async def list_prompts(request: Request):
    rows = await request.app.state.pool.fetch(
        """SELECT p.*, count(v.version) AS versions,
                  (SELECT max(live_at) FROM prompt_history h WHERE h.prompt = p.name) AS live_since
           FROM prompts p JOIN prompt_versions v ON v.prompt = p.name GROUP BY p.name ORDER BY p.name""")
    return {"prompts": [dict(r) for r in rows]}


@router.post("/prompts", status_code=201)
async def create_prompt(request: Request, body: PromptIn):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        try:
            await conn.execute("INSERT INTO prompts (name, description, live_version) VALUES ($1, $2, 1)", body.name, body.description)
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "A prompt with this name already exists.") from None
        await conn.execute("INSERT INTO prompt_versions (prompt, version, template, note) VALUES ($1, 1, $2, $3)",
                           body.name, body.template, body.note)
        await conn.execute("INSERT INTO prompt_history (prompt, version) VALUES ($1, 1)", body.name)
    return await get_prompt(request, body.name)


@router.get("/prompts/{name}")
async def get_prompt(request: Request, name: str):
    pool = request.app.state.pool
    p = await _prompt(pool, name)
    versions = await pool.fetch("SELECT version, template, note, created_at FROM prompt_versions WHERE prompt = $1 ORDER BY version DESC", name)
    history = await pool.fetch("SELECT version, live_at FROM prompt_history WHERE prompt = $1 ORDER BY id DESC LIMIT 20", name)
    return {**dict(p), "versions": [{**dict(v), "variables": prompts.variables_in(v["template"])} for v in versions],
            "history": [dict(h) for h in history], "locked": is_locked(request, name, OWN_PROMPTS)}


@router.delete("/prompts/{name}")
async def delete_prompt(request: Request, name: str):
    await _prompt(request.app.state.pool, name)
    await request.app.state.pool.execute("DELETE FROM prompts WHERE name = $1", name)
    return {"deleted": name}


@router.post("/prompts/{name}/versions", status_code=201)
async def add_version(request: Request, name: str, body: VersionIn):
    """A new version is not live. Existing versions are never changed."""
    hands_off(request, name, OWN_PROMPTS)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        # FOR UPDATE: two people saving at the same time get two different numbers.
        if await conn.fetchval("SELECT 1 FROM prompts WHERE name = $1 FOR UPDATE", name) is None:
            raise HTTPException(404, "No such prompt.")
        version = await conn.fetchval(
            """INSERT INTO prompt_versions (prompt, version, template, note)
               SELECT $1, max(version) + 1, $2, $3 FROM prompt_versions WHERE prompt = $1 RETURNING version""",
            name, body.template, body.note)
    return {"version": version, "variables": prompts.variables_in(body.template)}


async def _refuse_new_variables(pool: asyncpg.Pool, p: asyncpg.Record, version: int) -> None:
    """Apps send the variables that the live version needs. If a new version needs one more, every
    request would fail the moment it goes live."""
    known = prompts.variables_in(await _template(pool, p["name"], p["live_version"]))
    new = [v for v in prompts.variables_in(await _template(pool, p["name"], version)) if v not in known]
    if new:
        raise HTTPException(409, f"Version {version} needs {', '.join(new)}, which the live version {p['live_version']} doesn't. "
                                 "Requests that don't send it would fail. (If all apps do, send \"force\": true.)")


@router.post("/prompts/{name}/live")
async def make_live(request: Request, name: str, body: LiveIn):
    """Promote, or go back. Counts from the very next request on."""
    pool = request.app.state.pool
    p = await _prompt(pool, name)
    await _template(pool, name, body.version)
    if not body.force:
        await _refuse_new_variables(pool, p, body.version)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            """UPDATE prompts SET live_version = $2,
                      test_version = NULLIF(test_version, $2),
                      test_percent = CASE WHEN test_version = $2 THEN 0 ELSE test_percent END
               WHERE name = $1""", name, body.version)
        await conn.execute("INSERT INTO prompt_history (prompt, version) VALUES ($1, $2)", name, body.version)
    return await get_prompt(request, name)


@router.post("/prompts/{name}/test")
async def ab_test(request: Request, name: str, body: TestIn):
    """Give a version to some of the conversations. percent = 0 ends the test."""
    pool = request.app.state.pool
    p = await _prompt(pool, name)
    if body.percent:
        if body.version == p["live_version"]:
            raise HTTPException(422, "This version is live already.")
        await _refuse_new_variables(pool, p, body.version)
    await pool.execute("UPDATE prompts SET test_version = $2, test_percent = $3 WHERE name = $1",
                       name, body.version if body.percent else None, body.percent)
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
           GROUP BY 1 ORDER BY 1 DESC""", name, timedelta(hours=max(1, min(hours, 24 * 60))))
    return {"versions": [dict(r) for r in rows]}


# ---------- datasets ----------

@router.get("/datasets")
async def list_datasets(request: Request):
    rows = await request.app.state.pool.fetch(
        "SELECT name, description, jsonb_array_length(examples) AS size, updated_at FROM datasets ORDER BY name")
    return {"datasets": [dict(r) for r in rows]}


@router.get("/datasets/{name}")
async def get_dataset(request: Request, name: str):
    row = await request.app.state.pool.fetchrow("SELECT * FROM datasets WHERE name = $1", name)
    if row is None:
        raise HTTPException(404, "No such dataset.")
    return {**dict(row), "examples": json.loads(row["examples"]), "locked": is_locked(request, name, OWN_DATASETS)}


@router.delete("/datasets/{name}")
async def delete_dataset(request: Request, name: str):
    await get_dataset(request, name)
    await request.app.state.pool.execute("DELETE FROM datasets WHERE name = $1", name)
    return {"deleted": name}


@router.put("/datasets/{name}")
async def save_dataset(request: Request, name: str, body: DatasetIn):
    hands_off(request, name, OWN_DATASETS)
    if not prompts.is_name(name):
        raise HTTPException(422, "Use small letters, digits, dots and dashes for the name.")
    if problems := evals.problems_in(body.examples):
        raise HTTPException(422, "; ".join(problems[:5]))
    await request.app.state.pool.execute(
        """INSERT INTO datasets (name, description, examples) VALUES ($1, $2, $3)
           ON CONFLICT (name) DO UPDATE SET description = $2, examples = $3, updated_at = now()""",
        name, body.description, json.dumps(body.examples))
    return await get_dataset(request, name)


# ---------- eval runs ----------

@router.get("/models")
async def list_models(request: Request):
    # Without the spare: it is a different model every time, so its score would mean nothing.
    return {"models": [f"{p.name}/{m.name}" for p in request.app.state.settings.providers() for m in p.models if not m.spare]}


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
        raise HTTPException(422, f"That would be more than {MAX_QUESTIONS} questions. Use fewer versions, models or examples.")
    for version in versions:             # better a clear "no" now than a run full of errors
        needed = prompts.variables_in(await _template(pool, body.prompt, version))
        for i, example in enumerate(examples, 1):
            if missing := [v for v in needed if v not in example.get("variables", {})]:
                raise HTTPException(422, f"Example {i} has no value for {', '.join(missing)}, which version {version} needs.")
    run_id = await pool.fetchval(
        "INSERT INTO eval_runs (prompt, dataset, versions, models, examples) VALUES ($1, $2, $3, $4, $5) RETURNING id",
        body.prompt, body.dataset, versions, models, json.dumps(examples))
    return await get_run(request, run_id)


_SCORES = """SELECT version, model, count(*) AS asked, count(passed) AS answered, count(*) FILTER (WHERE passed) AS passed,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms, avg(cost_inr)::float8 AS cost_inr
             FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY version, model"""


def _run_view(run: asyncpg.Record, scores: list[asyncpg.Record]) -> dict[str, Any]:
    total = run["size"] * len(run["versions"]) * len(run["models"])
    return {"id": str(run["id"]), "prompt": run["prompt"], "dataset": run["dataset"], "versions": run["versions"],
            "models": run["models"], "status": run["status"], "created_at": run["created_at"], "finished_at": run["finished_at"],
            "total": total, "done": sum(s["asked"] for s in scores), "scores": [dict(s) for s in scores]}


@router.get("/evals")
async def list_runs(request: Request, prompt: str | None = None):
    pool = request.app.state.pool
    runs = await pool.fetch(
        """SELECT *, jsonb_array_length(examples) AS size FROM eval_runs WHERE $1::text IS NULL OR prompt = $1
           ORDER BY created_at DESC LIMIT 20""", prompt)
    return {"runs": [_run_view(r, await pool.fetch(_SCORES, r["id"])) for r in runs]}


@router.get("/evals/{run_id}")
async def get_run(request: Request, run_id: UUID):
    """The scores, and every single answer, so that nobody has to believe a percentage."""
    pool = request.app.state.pool
    run = await pool.fetchrow("SELECT *, jsonb_array_length(examples) AS size FROM eval_runs WHERE id = $1", run_id)
    if run is None:
        raise HTTPException(404, "No such run.")
    results = await pool.fetch(
        """SELECT example, version, model, passed, why, answer, latency_ms, cost_inr::float8 AS cost_inr, trace_id
           FROM eval_results WHERE run_id = $1 ORDER BY example, version, model""", run_id)
    return {**_run_view(run, await pool.fetch(_SCORES, run_id)), "examples": json.loads(run["examples"]),
            "results": [dict(r) for r in results]}


@router.post("/evals/{run_id}/stop")
async def stop_run(request: Request, run_id: UUID):
    await request.app.state.pool.execute(
        "UPDATE eval_runs SET status = 'stopped', finished_at = now() WHERE id = $1 AND status IN ('waiting', 'running')", run_id)
    return await get_run(request, run_id)
