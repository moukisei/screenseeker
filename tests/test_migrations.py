"""
Migrations must not destroy data.

`drop_watched` once used batch_alter_table, which rebuilds the table on SQLite;
the DROP cascaded away every streaming_offer and watchlist_entry in production.
Nothing caught it because the schema afterwards was correct - only rows were
gone. These run the real chain against a real file for that reason.
"""

import ast
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient

from screenseeker.database import session as db_session
from screenseeker.database.models import Base
from screenseeker.web.app import create_app

# Operations SQLite cannot do in place. Inside a batch_alter_table block these
# rebuild the table, and rebuilding `films` cascade-deletes its children.
REBUILDING_OPERATIONS = (
    "drop_column",
    "alter_column",
    "drop_constraint",
    "create_check_constraint",
    "create_unique_constraint",
    "create_foreign_key",
)


def _rebuilding_ops_inside_batch(source: str) -> list[str]:
    """
    Rebuild-forcing calls inside a `with op.batch_alter_table(...)` block.

    Parsed, not grepped: a substring search also matches the comments warning
    against it, so the guard would fire on migrations that got it right.
    """
    found = set()

    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.With):
            continue

        opens_batch = any(
            isinstance(item.context_expr, ast.Call)
            and getattr(item.context_expr.func, "attr", "") == "batch_alter_table"
            for item in node.items
        )
        if not opens_batch:
            continue

        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                name = getattr(inner.func, "attr", "")
                if name in REBUILDING_OPERATIONS:
                    found.add(name)

    return sorted(found)


@pytest.fixture
def migrated(tmp_path):
    """
    An alembic Config, and the database it will actually write to.

    env.py overwrites `sqlalchemy.url` with session.DATABASE_URL, so setting
    our own path here would be ignored and the tests would find nothing.
    """
    db = Path(str(db_session.DATABASE_URL).replace("sqlite:///", ""))

    cfg = Config("alembic.ini")
    cfg.attributes["configure_logger"] = False

    return cfg, db


def seed(db):
    """One film, with a child row in each table that cascades from it."""
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO films (letterboxd_title, letterboxd_year, date_added, watched, created_at) "
        "VALUES ('Heat', 1995, '2026-01-01', 0, '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO streaming_offers (film_id, country_code, country_name, provider_id, "
        "provider_name, monetization_type, checked_at, created_at) "
        "VALUES (1, 'FR', 'France', 8, 'Netflix', 'flatrate', '2026-01-01', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO members (letterboxd_username, display_name, active, created_at) "
        "VALUES ('alice', 'Alice', 1, '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO watchlist_entries (member_id, film_id, date_added, created_at) "
        "VALUES (1, 1, '2026-01-01', '2026-01-01')"
    )
    conn.commit()
    conn.close()


def counts(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT (SELECT count(*) FROM films), "
            "       (SELECT count(*) FROM streaming_offers), "
            "       (SELECT count(*) FROM watchlist_entries)"
        ).fetchone()
    finally:
        conn.close()


class TestNoCascadeWipe:
    def test_upgrading_to_head_keeps_offers_and_entries(self, migrated):
        """
        The regression. A film's offers and watchlist entries must survive
        every migration that touches the films table.
        """
        cfg, db = migrated

        # The last revision before anything alters films again.
        command.upgrade(cfg, "b7d4e8a91c30")
        seed(db)
        assert counts(db) == (1, 1, 1)

        command.upgrade(cfg, "head")

        assert counts(db) == (1, 1, 1), (
            "a migration cascade-deleted child rows - see this module's docstring; "
            "the usual cause is batch_alter_table on `films`"
        )

    def test_downgrading_keeps_them_too(self, migrated):
        cfg, db = migrated

        command.upgrade(cfg, "b7d4e8a91c30")
        seed(db)
        command.upgrade(cfg, "head")

        command.downgrade(cfg, "b7d4e8a91c30")

        assert counts(db) == (1, 1, 1)

    def test_no_revision_rebuilds_a_table_through_batch_mode(self):
        """
        Caught at authoring time rather than after it eats a database.

        batch_alter_table is fine for create_index, which SQLite does natively.
        Pairing it with an operation that forces a table rebuild is not.
        """
        offenders = {}
        for path in sorted(Path("src/screenseeker/migrations/versions").glob("*.py")):
            found = _rebuilding_ops_inside_batch(path.read_text())
            if found:
                offenders[path.name] = found

        assert offenders == {}, (
            f"{offenders} pair batch_alter_table with a rebuilding operation. "
            "That copies the table, DROPs the original and renames - which "
            "cascade-deletes streaming_offers and watchlist_entries. Use the "
            "plain op.* form; SQLite has supported native DROP COLUMN since 3.35."
        )


class TestChainIsSound:
    def test_upgrade_then_full_downgrade_then_upgrade(self, migrated):
        """The whole chain runs both ways without an error."""
        cfg, db = migrated

        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")

        assert counts(db) == (0, 0, 0)


def drift():
    """How the current database differs from what the models describe."""
    with db_session.engine.connect() as connection:
        return compare_metadata(MigrationContext.configure(connection), Base.metadata)


def revision(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    finally:
        conn.close()


def backups(db):
    return sorted(p.name for p in db.parent.glob("*.backup*"))


HEAD = "a4c9e1f7b352"


def create_all_as_it_was():
    """What init_db built before it ran migrations: no table added since then."""
    newer = {"subtitle_checks", "subtitle_requests", "film_facts"}
    tables = [t for t in Base.metadata.sorted_tables if t.name not in newer]
    Base.metadata.create_all(db_session.engine, tables=tables)


class TestInitDbUpgrades:
    """
    init_db used to call create_all: it added tables and recorded no revision,
    after which `alembic upgrade head` failed with "table already exists".
    """

    def test_the_migrations_and_the_models_agree(self, migrated):
        """New databases come from the models, old ones from the chain."""
        cfg, _ = migrated
        command.upgrade(cfg, "head")
        assert drift() == []

    def test_a_new_database_is_current_and_needs_no_backup(self, migrated):
        cfg, db = migrated

        db_session.init_db()

        assert revision(db) == HEAD
        assert drift() == []
        assert backups(db) == []
        command.upgrade(cfg, "head")

    @pytest.mark.parametrize("path", ["init_db", "alembic"])
    def test_a_database_made_by_create_all_upgrades(self, migrated, path):
        """What following the README's quick start used to leave behind."""
        cfg, db = migrated
        create_all_as_it_was()

        db_session.init_db() if path == "init_db" else command.upgrade(cfg, "head")

        assert revision(db) == HEAD
        assert drift() == []

    @pytest.mark.parametrize("path", ["init_db", "alembic"])
    def test_a_database_partly_ahead_of_its_revision_upgrades(self, migrated, path):
        """
        Migrated once, then run with newer code: create_all added the household
        and discovery tables, but could not drop the `watched` columns.
        """
        cfg, db = migrated
        command.upgrade(cfg, "a3f7c1d9e2b4")
        create_all_as_it_was()
        seed(db)

        db_session.init_db() if path == "init_db" else command.upgrade(cfg, "head")

        assert revision(db) == HEAD
        assert drift() == []
        assert counts(db) == (1, 1, 1)
        conn = sqlite3.connect(db)
        assert conn.execute("SELECT letterboxd_username FROM members").fetchall() == [("alice",)]
        conn.close()

    def test_films_from_before_the_household_still_get_an_owner(self, migrated):
        """Empty household tables must not be read as "already set up"."""
        cfg, db = migrated
        command.upgrade(cfg, "a3f7c1d9e2b4")
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO films (letterboxd_title, date_added, created_at) "
            "VALUES ('Heat', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
        conn.close()
        create_all_as_it_was()

        db_session.init_db()

        assert counts(db) == (1, 0, 1)

    def test_an_existing_database_is_backed_up_once(self, migrated):
        cfg, db = migrated
        command.upgrade(cfg, "b7d4e8a91c30")
        seed(db)

        db_session.init_db()
        db_session.init_db()

        assert backups(db) == [f"{db.name}.before-{HEAD}.backup"]
        assert counts(db.parent / backups(db)[0]) == (1, 1, 1)
        assert revision(db.parent / backups(db)[0]) == "b7d4e8a91c30"

    def test_starting_the_web_app_upgrades(self, migrated):
        """systemd runs uvicorn on create_app, so no CLI command comes first."""
        cfg, db = migrated
        command.upgrade(cfg, "a3f7c1d9e2b4")

        with TestClient(create_app()) as client:
            assert client.get("/discover").status_code == 200

        assert revision(db) == HEAD

    def test_automatic_matches_are_rechecked_and_chosen_ones_kept(self, migrated):
        cfg, db = migrated
        command.upgrade(cfg, "e5b2a9c7d410")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO films (letterboxd_title, tmdb_id, match_confidence, last_checked, "
            "date_added, created_at) VALUES (?, ?, ?, '2026-12-30', '2026-01-01', '2026-01-01')",
            [("Kes", 1, "exact"), ("Raw", 2, "manual")],
        )
        conn.commit()

        db_session.init_db()

        rows = conn.execute("SELECT tmdb_id, match_confidence, last_checked FROM films").fetchall()
        conn.close()
        assert rows == [(1, None, None), (2, "manual", "2026-12-30")]
