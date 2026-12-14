"""Software images: SHA-512 next to SHA-256 (EOS verifies images with SHA-512 or MD5 only).

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("software_images", sa.Column("sha512", sa.String(128), nullable=True))


def downgrade() -> None:
    op.drop_column("software_images", "sha512")
