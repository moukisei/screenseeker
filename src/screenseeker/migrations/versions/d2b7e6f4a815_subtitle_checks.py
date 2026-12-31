"""subtitle checks

What the Streaming Availability API said about each film's subtitles, and how
many requests were spent asking, so the free plan's limit is never reached.

Revision ID: d2b7e6f4a815
Revises: f1c8d3b6a490
Create Date: 2026-12-31 16:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d2b7e6f4a815"
down_revision: Union[str, Sequence[str], None] = "f1c8d3b6a490"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "subtitle_checks",
        sa.Column("tmdb_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("languages", sa.Text(), nullable=False),
        sa.Column("places", sa.Text(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("tmdb_id"),
    )
    op.create_table(
        "subtitle_requests",
        sa.Column("day", sa.String(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("day"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("subtitle_requests")
    op.drop_table("subtitle_checks")
