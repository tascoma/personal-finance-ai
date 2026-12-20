"""drop users for supabase auth

Revision ID: b8f5f7e74f0d
Revises: 5b306173bd77
Create Date: 2026-12-19 19:06:05.043523

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b8f5f7e74f0d'
down_revision: str | Sequence[str] | None = '5b306173bd77'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Sign-in moves to Supabase Auth: device_tokens.user_id now holds a Supabase user id."""
    op.drop_constraint('device_tokens_user_id_fkey', 'device_tokens', type_='foreignkey')
    # Tokens registered under the old user ids would never match again. The iOS app
    # registers its token again after signing in.
    op.execute("DELETE FROM device_tokens")
    op.drop_index('ix_users_email', table_name='users')
    op.drop_table('users')


def downgrade() -> None:
    """Brings back an empty users table: users must be created again by hand."""
    op.create_table('users',
    sa.Column('user_id', sa.UUID(), autoincrement=False, nullable=False),
    sa.Column('email', sa.VARCHAR(), autoincrement=False, nullable=False),
    sa.Column('hashed_password', sa.VARCHAR(), autoincrement=False, nullable=False),
    sa.Column('is_active', sa.BOOLEAN(), autoincrement=False, nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(), server_default=sa.text('now()'), autoincrement=False, nullable=False),
    sa.Column('token_version', sa.INTEGER(), server_default=sa.text('0'), autoincrement=False, nullable=False),
    sa.PrimaryKeyConstraint('user_id', name='users_pkey')
    )
    op.create_index('ix_users_email', 'users', ['email'], unique=True)
    op.execute("DELETE FROM device_tokens")
    op.create_foreign_key('device_tokens_user_id_fkey', 'device_tokens', 'users', ['user_id'], ['user_id'], ondelete='CASCADE')
