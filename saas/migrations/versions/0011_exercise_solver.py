"""esercizi guidati: tabella exercises e ai_jobs con target materiale/esercizio

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "exercises",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("course_id", sa.Uuid(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("material_id", sa.Uuid(), sa.ForeignKey("materials.id", ondelete="CASCADE")),
        sa.Column("lesson_id", sa.Uuid(), sa.ForeignKey("lessons.id", ondelete="SET NULL")),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("topic", sa.String(120)),
        sa.Column("difficulty", sa.Integer(), nullable=False),
        sa.Column("source_label", sa.String(300)),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_exercises_course_id", "exercises", ["course_id"])
    op.create_index("ix_exercises_material_id", "exercises", ["material_id"])
    op.create_index("ix_exercises_lesson_id", "exercises", ["lesson_id"])

    # Un job ha un solo target: lezione, materiale o esercizio. I job del solver hanno lesson_id NULL.
    op.alter_column("ai_jobs", "lesson_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("ai_jobs", sa.Column("material_id", sa.Uuid()))
    op.add_column("ai_jobs", sa.Column("exercise_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_ai_jobs_material_id", "ai_jobs", "materials", ["material_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        "fk_ai_jobs_exercise_id", "ai_jobs", "exercises", ["exercise_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index("ix_ai_jobs_material_id", "ai_jobs", ["material_id"])
    op.create_index("ix_ai_jobs_exercise_id", "ai_jobs", ["exercise_id"])
    for column in ("material_id", "exercise_id"):
        op.create_index(
            f"uq_ai_jobs_{column.removesuffix('_id')}_active", "ai_jobs", [column, "kind"], unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        )
    op.create_check_constraint(
        "ck_ai_jobs_one_target", "ai_jobs", "num_nonnulls(lesson_id, material_id, exercise_id) = 1"
    )


def downgrade():
    op.drop_constraint("ck_ai_jobs_one_target", "ai_jobs", type_="check")
    for column in ("material_id", "exercise_id"):
        op.drop_index(f"uq_ai_jobs_{column.removesuffix('_id')}_active", table_name="ai_jobs")
    op.drop_index("ix_ai_jobs_exercise_id", table_name="ai_jobs")
    op.drop_index("ix_ai_jobs_material_id", table_name="ai_jobs")
    op.drop_constraint("fk_ai_jobs_exercise_id", "ai_jobs", type_="foreignkey")
    op.drop_constraint("fk_ai_jobs_material_id", "ai_jobs", type_="foreignkey")
    op.drop_column("ai_jobs", "exercise_id")
    op.drop_column("ai_jobs", "material_id")
    # I job del solver non hanno lezione: la colonna può tornare NOT NULL solo senza di loro.
    op.execute("DELETE FROM ai_jobs WHERE lesson_id IS NULL")
    op.alter_column("ai_jobs", "lesson_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_table("exercises")
