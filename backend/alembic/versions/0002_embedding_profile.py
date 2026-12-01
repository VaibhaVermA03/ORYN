"""track the embedding model behind each document's vectors

Additive only: two nullable columns. No document, chunk or vector is deleted.

Revision ID: 0002
Revises: 0001
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('documents', sa.Column('embedding_profile', sa.String(length=200), nullable=True))
    op.add_column('documents', sa.Column('vector_profiles', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    # Rows that already exist may have OpenAI vectors in the original namespace. embedding_profile
    # stays NULL (meaning "legacy OpenAI"); vector_profiles remembers where to delete them from.
    op.execute("UPDATE documents SET vector_profiles = '[\"openai:legacy\"]'::jsonb")


def downgrade() -> None:
    op.drop_column('documents', 'vector_profiles')
    op.drop_column('documents', 'embedding_profile')
