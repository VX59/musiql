"""GIN index on tags -> 'labels'

Revision ID: 666ea74b389b
Revises: bf60d51b3a4a
Create Date: 2026-12-06 23:11:21

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "666ea74b389b"
down_revision: str | Sequence[str] | None = "bf60d51b3a4a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # The expression must match nl_search.tools._tag_labels() (tags -> 'labels'),
    # not the subscript tags['labels'], or the planner won't use it.
    # jsonb_path_ops serves @>.
    op.execute(
        "CREATE INDEX ix_music_repository_tag_labels "
        "ON music_repository USING gin ((tags -> 'labels') jsonb_path_ops)"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP INDEX IF EXISTS ix_music_repository_tag_labels")
