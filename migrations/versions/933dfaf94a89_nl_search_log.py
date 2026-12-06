"""nl search log

Revision ID: 933dfaf94a89
Revises: 024b89cf01d9
Create Date: 2026-12-06 03:44:19

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "933dfaf94a89"
down_revision: str | Sequence[str] | None = "024b89cf01d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "nl_search_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("query", sa.String(), nullable=False),
        sa.Column("trigger", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column(
            "result_uris",
            postgresql.ARRAY(sa.String()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("rejected", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("trace", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("llm_calls", sa.Integer(), nullable=True),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.uri"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_nl_search_log_job_id"), "nl_search_log", ["job_id"], unique=True
    )
    op.create_index(
        op.f("ix_nl_search_log_user_id"), "nl_search_log", ["user_id"], unique=False
    )
    op.create_index(
        "ix_nl_search_log_user_created",
        "nl_search_log",
        ["user_id", sa.text("created_at DESC")],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_nl_search_log_user_created", table_name="nl_search_log")
    op.drop_index(op.f("ix_nl_search_log_user_id"), table_name="nl_search_log")
    op.drop_index(op.f("ix_nl_search_log_job_id"), table_name="nl_search_log")
    op.drop_table("nl_search_log")
