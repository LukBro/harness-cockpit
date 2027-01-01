"""Zuzycie runu (HAR-248).

Odwzorowanie 1:1 cockpit.db.models: w `step_run` zrodlo kosztu, model, czas, liczba narzedzi
i koszt z cennika; w `run` preset. Wszystkie nullable, bez przepisywania danych.

Downgrade GUBI te pomiary.

Revision ID: 0022
Revises: 0021
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("step_run", sa.Column("cost_source", sa.String(20), nullable=True))
    op.add_column("step_run", sa.Column("model", sa.String(100), nullable=True))
    op.add_column("step_run", sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.add_column("step_run", sa.Column("tool_calls", sa.Integer(), nullable=True))
    op.add_column("step_run", sa.Column("cost_estimate_usd", sa.Float(), nullable=True))
    op.add_column("run", sa.Column("preset", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("run", "preset")
    op.drop_column("step_run", "cost_estimate_usd")
    op.drop_column("step_run", "tool_calls")
    op.drop_column("step_run", "duration_ms")
    op.drop_column("step_run", "model")
    op.drop_column("step_run", "cost_source")
