"""sessions remember rotation and which sign-in they belong to

Both columns are nullable with no default, so adding them rewrites nothing. Existing rows stay
empty: a token rotated before this migration is answered as an ended session, not as reuse.

Revision ID: b7e3c1a94d52
Revises: eaf7f1e65da7
Create Date: 2026-11-28 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e3c1a94d52"
down_revision: str | None = "eaf7f1e65da7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sessions", sa.Column("family_id", sa.UUID(), nullable=True))
    op.create_index("ix_sessions_family_id", "sessions", ["family_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_sessions_family_id", table_name="sessions")
    op.drop_column("sessions", "family_id")
    op.drop_column("sessions", "rotated_at")
