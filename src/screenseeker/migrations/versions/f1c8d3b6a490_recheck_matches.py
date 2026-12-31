"""recheck automatic TMDB matches

Matches made before titles were compared cannot be trusted, whatever
confidence they claim: a short film and a feature with the same name both said
"exact". Forgetting the confidence makes the next refresh search again, once.
Matches a person chose are kept.

Only data; no table changes.

Revision ID: f1c8d3b6a490
Revises: e5b2a9c7d410
Create Date: 2026-12-30 14:00:00.000000

"""

from typing import Sequence, Union

from alembic import op

revision: str = "f1c8d3b6a490"
down_revision: Union[str, Sequence[str], None] = "e5b2a9c7d410"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade data."""
    op.execute(
        "UPDATE films SET match_confidence = NULL, last_checked = NULL "
        "WHERE match_confidence IS NULL OR match_confidence != 'manual'"
    )


def downgrade() -> None:
    """Nothing to undo: a refresh fills both columns in again."""
