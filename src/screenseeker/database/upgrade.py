"""
Bringing a database file to the schema this version of the code expects.

Used by init_db, so every entry point upgrades on its own. `alembic upgrade
head` from a checkout runs the same migrations and stays available.
"""

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect

from ..logger import get_logger
from .models import Base

logger = get_logger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def _config() -> Config:
    # No ini file on purpose: loading one makes env.py reconfigure logging,
    # which would silence the application's own loggers.
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    return config


def _back_up(path: Path, revision: str) -> Path:
    """
    Snapshot the database before changing it. A migration has eaten rows before.

    Never overwrites: if an upgrade fails and is retried, the first copy is the
    one worth keeping. Written under a temporary name so that a copy cut short
    is not mistaken for a good one.
    """
    target = path.with_name(f"{path.name}.before-{revision}.backup")
    if target.exists():
        return target

    partial = target.with_name(f"{target.name}.partial")
    source, copy = sqlite3.connect(path), sqlite3.connect(partial)
    try:
        # Not a file copy: recent writes may still be in the -wal file.
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    partial.replace(target)
    return target


def upgrade_database(engine: Engine, path: Path) -> None:
    """Create the schema in an empty database, or migrate an existing one."""
    config = _config()
    head = ScriptDirectory.from_config(config).get_current_head()

    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
        is_empty = not inspect(connection).get_table_names()

    if current == head:
        return

    if is_empty:
        Base.metadata.create_all(bind=engine)
        command.stamp(config, "head")
        logger.info(f"Created a new database at {path}")
        return

    backup = _back_up(path, str(head))
    logger.info(f"Upgrading the database to {head}. Backup: {backup}")
    command.upgrade(config, "head")
