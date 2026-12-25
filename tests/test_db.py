"""The database at the start of a program."""

import os

from tomato import db


async def test_the_schema_only_runs_if_it_has_changed(tmp_path, monkeypatch):
    """Every "ALTER TABLE" locks its table for a moment, also if there is nothing to alter. With five
    programs starting, customers had to wait for seconds."""
    monkeypatch.setattr(db, "SCHEMA_FILES", tmp_path)
    file = tmp_path / "test.sql"
    pool = await db.create_pool(os.environ["DATABASE_URL"])
    try:
        await pool.execute("DROP TABLE IF EXISTS schema_runs; CREATE TABLE schema_runs (note text)")

        async def runs(sql: str) -> list[str]:
            file.write_text(sql)
            await db.apply_schema(pool, "test.sql")
            return [r["note"] for r in await pool.fetch("SELECT note FROM schema_runs")]

        first, second = "INSERT INTO schema_runs VALUES ('one')", "INSERT INTO schema_runs VALUES ('two')"
        assert await runs(first) == ["one"]
        assert await runs(first) == ["one"]              # the same file again: nothing happens
        assert await runs(second) == ["one", "two"]
    finally:
        await pool.execute("DROP TABLE schema_runs; DELETE FROM applied_schemas WHERE file = 'test.sql'")
        await pool.close()
