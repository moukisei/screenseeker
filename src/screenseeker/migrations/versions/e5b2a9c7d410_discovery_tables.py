"""discovery tables

Watch history, TMDB recommendations, and the films suggested from them.
Only creates tables; nothing existing is altered.

Revision ID: e5b2a9c7d410
Revises: c4a1f60d8e27
Create Date: 2026-12-27 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from screenseeker.migrations.existing import has_table

revision: str = "e5b2a9c7d410"
down_revision: Union[str, Sequence[str], None] = "c4a1f60d8e27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    if not has_table("watched_films"):
        op.create_table(
            "watched_films",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("member_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(), nullable=False),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=True),
            sa.Column("rating", sa.Float(), nullable=True),
            sa.Column("watched_on", sa.String(), nullable=True),
            sa.Column("searched_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_watched_films_member_id", "watched_films", ["member_id"])
        op.create_index("ix_watched_films_tmdb_id", "watched_films", ["tmdb_id"])

    if not has_table("discover_seeds"):
        op.create_table(
            "discover_seeds",
            sa.Column("tmdb_id", sa.Integer(), autoincrement=False, nullable=False),
            sa.Column("title", sa.String(), nullable=False),
            sa.Column("traits", sa.Text(), nullable=False),
            sa.Column("fetched_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("tmdb_id"),
        )

    if not has_table("discover_lists"):
        op.create_table(
            "discover_lists",
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("tmdb_ids", sa.Text(), nullable=False),
            sa.Column("fetched_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )

    if not has_table("discover_films"):
        op.create_table(
            "discover_films",
            sa.Column("tmdb_id", sa.Integer(), autoincrement=False, nullable=False),
            sa.Column("title", sa.String(), nullable=False),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("poster_path", sa.String(), nullable=True),
            sa.Column("vote_average", sa.Float(), nullable=True),
            sa.Column("vote_count", sa.Integer(), nullable=False),
            sa.Column("checked_at", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("tmdb_id"),
        )

    if not has_table("discover_offers"):
        op.create_table(
            "discover_offers",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("tmdb_id", sa.Integer(), nullable=False),
            sa.Column("country_code", sa.String(length=2), nullable=False),
            sa.Column("country_name", sa.String(), nullable=False),
            sa.Column("provider_id", sa.Integer(), nullable=False),
            sa.Column("provider_name", sa.String(), nullable=False),
            sa.Column("monetization_type", sa.String(), nullable=False),
            sa.Column("streaming_url", sa.Text(), nullable=True),
            sa.Column("logo_path", sa.String(), nullable=True),
            sa.ForeignKeyConstraint(["tmdb_id"], ["discover_films.tmdb_id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_discover_offers_tmdb_id", "discover_offers", ["tmdb_id"])

    if not has_table("discover_hidden"):
        op.create_table(
            "discover_hidden",
            sa.Column("member_id", sa.Integer(), nullable=False),
            sa.Column("tmdb_id", sa.Integer(), autoincrement=False, nullable=False),
            sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("member_id", "tmdb_id"),
        )


def downgrade() -> None:
    """Downgrade schema."""
    for table in (
        "discover_hidden",
        "discover_offers",
        "discover_films",
        "discover_lists",
        "discover_seeds",
        "watched_films",
    ):
        op.drop_table(table)
