"""film facts

Who chose which film and what it won, from the public lists behind the reasons
to watch a film.

Revision ID: a4c9e1f7b352
Revises: d2b7e6f4a815
Create Date: 2026-12-31 20:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a4c9e1f7b352"
down_revision: Union[str, Sequence[str], None] = "d2b7e6f4a815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "film_facts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("tmdb_id", sa.Integer(), nullable=True),
        sa.Column("title_key", sa.String(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("directors", sa.String(), nullable=True),
        sa.Column("who", sa.String(), nullable=True),
        sa.Column("prize", sa.String(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_film_facts_tmdb_id", "film_facts", ["tmdb_id"])
    op.create_index("ix_film_facts_title_key", "film_facts", ["title_key"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_film_facts_title_key", table_name="film_facts")
    op.drop_index("ix_film_facts_tmdb_id", table_name="film_facts")
    op.drop_table("film_facts")
