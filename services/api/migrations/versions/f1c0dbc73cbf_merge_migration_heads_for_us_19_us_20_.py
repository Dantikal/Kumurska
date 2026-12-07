"""merge migration heads for US-19 US-20 US-33 US-36

Revision ID: f1c0dbc73cbf
Revises: 17ff4d1d3e8b, 3c905b3fbb69, 5dc3a74b811b, b5554168f316
"""

from alembic import op
import sqlalchemy as sa


revision = 'f1c0dbc73cbf'
down_revision = ('17ff4d1d3e8b', '3c905b3fbb69', '5dc3a74b811b', 'b5554168f316')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
