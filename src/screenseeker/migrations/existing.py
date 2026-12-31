"""
What a database already has, for migrations that must tolerate finding it.

Until init_db started migrating, it called create_all, which adds missing
tables but records no revision. Databases from that time are ahead of their
recorded revision, some only partly, so each step up to e5b2a9c7d410 checks
before it acts. Later migrations can assume the recorded revision is true.
"""

import sqlalchemy as sa
from alembic import op


def has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
