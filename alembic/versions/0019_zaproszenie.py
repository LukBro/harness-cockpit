"""Zaproszenia do zespolu (HAR-217).

Odwzorowanie 1:1 cockpit.db.models.Zaproszenie. Typ `rolawzespole` juz istnieje (0004),
wiec go nie tworzymy ani nie usuwamy.

Downgrade usuwa tabele, wiec GUBI oczekujace zaproszenia: rozeslane linki przestana dzialac.

Revision ID: 0019
Revises: 0018
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CZYNNE = sa.text("przyjete_at IS NULL AND odwolane_at IS NULL")


def upgrade() -> None:
    op.create_table(
        "zaproszenie",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenant.id"), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column(
            "rola",
            postgresql.ENUM("owner", "admin", "member", "viewer",
                            name="rolawzespole", create_type=False),
            nullable=False,
        ),
        sa.Column("token_skrot", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wygasa_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("przyjete_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("odwolane_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_skrot", name="uq_zaproszenie_token_skrot"),
    )
    op.create_index("ix_zaproszenie_tenant_id", "zaproszenie", ["tenant_id"])
    op.create_index(
        "uq_zaproszenie_czynne", "zaproszenie", ["tenant_id", "email"], unique=True,
        postgresql_where=_CZYNNE,
    )


def downgrade() -> None:
    op.drop_index("uq_zaproszenie_czynne", table_name="zaproszenie")
    op.drop_index("ix_zaproszenie_tenant_id", table_name="zaproszenie")
    op.drop_table("zaproszenie")
