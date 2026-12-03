"""An expert judgment may name the S6 record it is compared with

With S9 off there is no assessment to compare an expert's calls with, so each S9-off
judgment stores the in-depth analysis (S6) record chosen at the draw, and a later S6 re-run
does not change the comparison (docs/specs/2026-12-03-landscape-blind-and-expert-without-s9-design.md
C2):

- landscape_expert_judgments: landscape_deep_id -> landscape_deep ON DELETE SET NULL
  (fk_landscape_expert_judgments_landscape_deep_id), indexed by
  ix_landscape_expert_judgments_landscape_deep_id. Nullable: S9-on judgments name an
  assessment instead, and rows drawn before 0079 name none.

OLD CODE ON THE NEW SCHEMA is safe: it never reads or writes the new column.

NEW CODE ON THE OLD SCHEMA fails: every Landscape page loads landscape_expert_judgments
through the ORM, which maps landscape_deep_id, so each raises UndefinedColumn. Migrate
before the new images serve.

ALTER TABLE takes a brief ACCESS EXCLUSIVE lock on landscape_expert_judgments, and the
foreign key also locks landscape_deep (written only by the landscaping worker); a 10 s
lock_timeout rollback is harmless, re-run.

Downgrade drops the index, the foreign key and the column; the stored S6 links are lost.

Revision ID: 0079
Revises: 0078
Create Date: 2026-12-03
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0079"
down_revision: str | None = "0078"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "landscape_expert_judgments",
        sa.Column("landscape_deep_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    # Named to match the model; postflight pins both names.
    op.create_foreign_key(
        "fk_landscape_expert_judgments_landscape_deep_id",
        "landscape_expert_judgments", "landscape_deep",
        ["landscape_deep_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index(
        "ix_landscape_expert_judgments_landscape_deep_id",
        "landscape_expert_judgments",
        ["landscape_deep_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_landscape_expert_judgments_landscape_deep_id",
        table_name="landscape_expert_judgments",
    )
    op.drop_constraint(
        "fk_landscape_expert_judgments_landscape_deep_id", "landscape_expert_judgments",
        type_="foreignkey",
    )
    op.drop_column("landscape_expert_judgments", "landscape_deep_id")
