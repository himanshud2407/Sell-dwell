"""rename mapped_to_lms_field to mapped_to_sell_dwell_field

Revision ID: b3c4d5e6f7a8
Revises: a24f74235d28
Create Date: 2026-12-11 17:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b3c4d5e6f7a8'
down_revision: Union[str, Sequence[str], None] = 'a24f74235d28'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Rename mapped_to_lms_field column to mapped_to_sell_dwell_field."""
    op.alter_column(
        'facebook_lead_form_questions',
        'mapped_to_lms_field',
        new_column_name='mapped_to_sell_dwell_field',
        existing_type=sa.Text(),
        existing_nullable=True,
    )


def downgrade() -> None:
    """Revert mapped_to_sell_dwell_field column back to mapped_to_lms_field."""
    op.alter_column(
        'facebook_lead_form_questions',
        'mapped_to_sell_dwell_field',
        new_column_name='mapped_to_lms_field',
        existing_type=sa.Text(),
        existing_nullable=True,
    )
