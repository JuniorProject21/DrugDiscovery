"""The Alembic migrations, which until now were only ever run by hand.

A teammate pulling the branch runs `alembic upgrade head` on an empty database. If that does
not produce the schema the code expects, every request fails at once.
"""

import sqlite3

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.data.models import Base

BACKEND = __import__("pathlib").Path(__file__).resolve().parents[1]


def _alembic(url: str) -> Config:
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "app" / "data" / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


@pytest.fixture
def empty_db(tmp_path, monkeypatch):
    """A throwaway database, and the environment pointed at it.

    `migrations/env.py` takes its URL from the app's own settings, not from the Alembic config,
    so setting `sqlalchemy.url` alone would run these against whatever database is configured
    on this machine -- which during development is the real one.
    """
    from app.config import get_settings

    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    monkeypatch.setenv("INHIBITAI_DATABASE_URL", url)
    get_settings.cache_clear()
    yield url
    get_settings.cache_clear()


def test_an_empty_database_upgrades_to_the_current_schema(empty_db):
    """Everything the models declare must exist after the migrations run, with no table left out."""
    command.upgrade(_alembic(empty_db), "head")

    inspector = inspect(create_engine(empty_db))
    migrated = set(inspector.get_table_names()) - {"alembic_version"}
    declared = set(Base.metadata.tables)
    assert declared - migrated == set(), f"the migrations never create {sorted(declared - migrated)}"

    for table in declared:
        columns = {c["name"] for c in inspector.get_columns(table)}
        expected = {c.name for c in Base.metadata.tables[table].columns}
        assert expected - columns == set(), f"{table} is missing {sorted(expected - columns)}"


def test_the_newest_columns_are_really_there(empty_db):
    """The three added most recently, which are also the ones a stale database lacks."""
    command.upgrade(_alembic(empty_db), "head")
    inspector = inspect(create_engine(empty_db))
    assert "last_seen_at" in {c["name"] for c in inspector.get_columns("users")}
    assert "calibrated" in {c["name"] for c in inspector.get_columns("predictions")}
    assert "age" in {c["name"] for c in inspector.get_columns("users")}


def test_the_migrations_can_be_unwound_and_replayed(empty_db):
    """A downgrade that does not work means a failed deployment cannot be rolled back."""
    config = _alembic(empty_db)
    command.upgrade(config, "head")
    command.downgrade(config, "base")

    remaining = set(inspect(create_engine(empty_db)).get_table_names()) - {"alembic_version"}
    assert not remaining, f"downgrade left {sorted(remaining)} behind"

    command.upgrade(config, "head")
    assert "users" in inspect(create_engine(empty_db)).get_table_names()


def test_each_migration_applies_on_its_own(empty_db):
    """Stepping version by version catches a migration that only works when it is run with
    the others, which is how a half-upgraded database happens."""
    from alembic.script import ScriptDirectory

    config = _alembic(empty_db)
    revisions = list(reversed(list(ScriptDirectory.from_config(config).walk_revisions())))
    assert len(revisions) >= 6, "expected the six migrations that exist"
    for revision in revisions:
        command.upgrade(config, revision.revision)

    with sqlite3.connect(empty_db.replace("sqlite:///", "")) as db:
        version = db.execute("select version_num from alembic_version").fetchone()[0]
    assert version == revisions[-1].revision
