"""critics and viewers

The place a film has on a critics' list, and how many people its TMDB rating
comes from.

Revision ID: b8d2f5a07c64
Revises: a4c9e1f7b352
Create Date: 2027-01-01 17:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from screenseeker.migrations.existing import has_column

revision: str = "b8d2f5a07c64"
down_revision: Union[str, Sequence[str], None] = "a4c9e1f7b352"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("film_facts", sa.Column("place", sa.Integer(), nullable=True))
    # `films` is old enough for create_all to have brought it up to date.
    if not has_column("films", "vote_count"):
        op.add_column("films", sa.Column("vote_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("films", "vote_count")
    op.drop_column("film_facts", "place")
