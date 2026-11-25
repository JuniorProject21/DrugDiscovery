"""whether a prediction's score is a calibrated probability or a ranking score

The Extra Trees bundle is backed by conformal prediction, so its score can be shown as a
confidence. The group's three-way hybrid produces a ranking score with no calibration. Both may
be in the table at once, so each row records which kind of number it holds. Existing rows came
from the Extra Trees model and are true.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-20
"""

from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('predictions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('calibrated', sa.Boolean(), nullable=False,
                                      server_default=sa.text('1')))


def downgrade() -> None:
    with op.batch_alter_table('predictions', schema=None) as batch_op:
        batch_op.drop_column('calibrated')
