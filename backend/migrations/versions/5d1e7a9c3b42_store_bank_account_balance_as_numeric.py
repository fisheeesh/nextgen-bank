"""store bank account balance as numeric

Revision ID: 5d1e7a9c3b42
Revises: 1c7c3b6ab9d2
Create Date: 2026-12-09 15:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "5d1e7a9c3b42"
down_revision: Union[str, None] = "1c7c3b6ab9d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "bankaccount",
        "balance",
        existing_type=sa.Float(),
        type_=sa.Numeric(precision=18, scale=2),
        existing_nullable=False,
        postgresql_using="round(balance::numeric, 2)",
    )


def downgrade() -> None:
    op.alter_column(
        "bankaccount",
        "balance",
        existing_type=sa.Numeric(precision=18, scale=2),
        type_=sa.Float(),
        existing_nullable=False,
        postgresql_using="balance::double precision",
    )
