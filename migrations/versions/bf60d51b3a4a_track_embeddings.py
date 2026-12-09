"""track embeddings (pgvector)

Revision ID: bf60d51b3a4a
Revises: 9407394fd6e4
Create Date: 2026-12-06 19:48:15

"""

from collections.abc import Sequence

import pgvector.sqlalchemy
import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "bf60d51b3a4a"
down_revision: str | Sequence[str] | None = "9407394fd6e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "track_embeddings",
        sa.Column("uri", sa.String(), nullable=False),
        sa.Column("embedding", pgvector.sqlalchemy.Vector(dim=512), nullable=False),
        sa.ForeignKeyConstraint(["uri"], ["music_repository.uri"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("uri"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    # The vector extension is intentionally left installed.
    op.drop_table("track_embeddings")
