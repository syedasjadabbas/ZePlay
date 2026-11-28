"""widen profiles.pin and hash existing plaintext PINs

Revision ID: p115r13r174q
Revises: o114q12q163p
Create Date: 2026-11-28 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import bcrypt

# revision identifiers, used by Alembic.
revision = 'p115r13r174q'
down_revision = 'o114q12q163p'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("profiles") as batch_op:
        batch_op.alter_column(
            "pin",
            existing_type=sa.String(length=4),
            type_=sa.String(length=100),
            existing_nullable=True,
        )

    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT profile_id, pin FROM profiles WHERE pin IS NOT NULL AND pin NOT LIKE '$2%'")
    ).fetchall()
    for profile_id, pin in rows:
        hashed = bcrypt.hashpw(str(pin).encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")
        conn.execute(
            sa.text("UPDATE profiles SET pin = :pin WHERE profile_id = :pid"),
            {"pin": hashed, "pid": profile_id},
        )


def downgrade() -> None:
    # Hashed PINs cannot be shortened back to 4 characters; clear them instead.
    op.execute("UPDATE profiles SET pin = NULL WHERE pin IS NOT NULL AND length(pin) > 4")
    with op.batch_alter_table("profiles") as batch_op:
        batch_op.alter_column(
            "pin",
            existing_type=sa.String(length=100),
            type_=sa.String(length=4),
            existing_nullable=True,
        )
