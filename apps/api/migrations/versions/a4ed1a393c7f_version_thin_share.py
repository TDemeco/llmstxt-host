"""version thin share

Revision ID: a4ed1a393c7f
Revises: 708a3cd51084
Create Date: 2026-07-19 09:10:30.497058

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4ed1a393c7f'
down_revision: Union[str, Sequence[str], None] = '708a3cd51084'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('versions', sa.Column('thin_share', sa.Float(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('versions', 'thin_share')
