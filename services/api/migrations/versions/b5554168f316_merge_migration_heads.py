"""merge migration heads

Revision ID: b5554168f316
Revises: 0f658e8bab94, bd7f21d21bef
"""

from alembic import op
import sqlalchemy as sa


revision = 'b5554168f316'
down_revision = ('0f658e8bab94', 'bd7f21d21bef')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
