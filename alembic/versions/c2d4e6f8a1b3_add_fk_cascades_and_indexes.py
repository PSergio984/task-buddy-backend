"""add fk cascades and indexes for task deletion and notification dedup

Revision ID: c2d4e6f8a1b3
Revises: a9c1d2e3f4b5
Create Date: 2026-12-10

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c2d4e6f8a1b3"
down_revision: str | None = "a9c1d2e3f4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def upgrade() -> None:
    with op.batch_alter_table("tbl_subtasks") as batch_op:
        batch_op.drop_constraint("fk_tbl_subtasks_task_id_tbl_tasks", type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_tbl_subtasks_task_id_tbl_tasks",
            "tbl_tasks",
            ["task_id"],
            ["id"],
            ondelete="CASCADE",
        )

    conn = op.get_bind()
    inspector = sa.inspect(conn)
    fk_names = [
        fk["name"]
        for fk in inspector.get_foreign_keys("tbl_breakdown_answers")
        if fk.get("constrained_columns") == ["context_task_id"] and fk.get("name")
    ]
    if conn.dialect.name == "sqlite" and not fk_names:
        fk_names = ["fk_tbl_breakdown_answers_context_task_id_tbl_tasks"]

    with op.batch_alter_table(
        "tbl_breakdown_answers",
        naming_convention=_NAMING_CONVENTION,
    ) as batch_op:
        for fk_name in fk_names:
            batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_tbl_breakdown_answers_context_task_id_tbl_tasks",
            "tbl_tasks",
            ["context_task_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_tbl_breakdown_answers_context_task_id", ["context_task_id"])

    op.create_index("ix_tbl_notifications_task_id", "tbl_notifications", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_tbl_notifications_task_id", table_name="tbl_notifications")

    with op.batch_alter_table("tbl_breakdown_answers") as batch_op:
        batch_op.drop_index("ix_tbl_breakdown_answers_context_task_id")
        batch_op.drop_constraint(
            "fk_tbl_breakdown_answers_context_task_id_tbl_tasks", type_="foreignkey"
        )
        batch_op.create_foreign_key(
            "fk_tbl_breakdown_answers_context_task_id_tbl_tasks",
            "tbl_tasks",
            ["context_task_id"],
            ["id"],
        )

    with op.batch_alter_table("tbl_subtasks") as batch_op:
        batch_op.drop_constraint("fk_tbl_subtasks_task_id_tbl_tasks", type_="foreignkey")
        batch_op.create_foreign_key(
            "fk_tbl_subtasks_task_id_tbl_tasks",
            "tbl_tasks",
            ["task_id"],
            ["id"],
        )
