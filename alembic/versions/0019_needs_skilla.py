"""Wymagane capabilities skilla (`needs`) w katalogu definicji (HAR-278).

Bez uzupelniania starych wierszy: NULL to "nieznane" do najblizszego odswiezenia katalogu.

Revision ID: 0019
Revises: 0018
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: Union[str, None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("definicja", sa.Column("needs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("definicja", "needs")
