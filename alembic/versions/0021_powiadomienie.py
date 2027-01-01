"""Powiadomienia o runach (HAR-218).

Odwzorowanie 1:1 cockpit.db.models: tabela `powiadomienie`, `run.user_id` (kto uruchomil run)
i `membership.powiadomienia` (ustawienia; NULL to domyslne).

Downgrade GUBI powiadomienia, ich ustawienia i informacje, kto uruchomil run.

Revision ID: 0021
Revises: 0020
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("run", sa.Column("user_id", sa.String(36), nullable=True))
    op.create_foreign_key("run_user_id_fkey", "run", "user", ["user_id"], ["id"])
    op.add_column("membership", sa.Column("powiadomienia", sa.JSON(), nullable=True))
    op.create_table(
        "powiadomienie",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenant.id"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("run.id"), nullable=False),
        sa.Column("rodzaj", sa.String(20), nullable=False),
        sa.Column("step_id", sa.String(100), nullable=True),
        sa.Column("utworzone_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("przeczytane_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("wyslane_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pominiete_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("run_id", "rodzaj", name="uq_powiadomienie_run_rodzaj"),
    )
    op.create_index("ix_powiadomienie_odbiorca", "powiadomienie", ["tenant_id", "user_id"])


def downgrade() -> None:
    op.drop_index("ix_powiadomienie_odbiorca", table_name="powiadomienie")
    op.drop_table("powiadomienie")
    op.drop_column("membership", "powiadomienia")
    op.drop_constraint("run_user_id_fkey", "run", type_="foreignkey")
    op.drop_column("run", "user_id")
