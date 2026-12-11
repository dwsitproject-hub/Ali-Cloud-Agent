"""local username + password sign-in beside the DWS Hub

Three nullable/defaulted columns on `users`, so every existing row (every Hub
user) is untouched and still cannot sign in with a password: a NULL
password_hash is "this account has no local password".

The failure counter and lockout are columns rather than process memory because
the app runs as two nodes behind a load balancer; a per-node counter would hand
a guesser one allowance per node.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
"""
import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("password_hash", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("failed_logins", sa.Integer(), nullable=False,
                                   server_default="0"))
        batch.add_column(sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    with op.batch_alter_table("users") as batch:
        batch.drop_column("locked_until")
        batch.drop_column("failed_logins")
        batch.drop_column("password_hash")
