from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE admin_appointments (
            actor_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            request_id INTEGER NOT NULL,
            token TEXT NOT NULL UNIQUE,
            target_id INTEGER,
            expires_at INTEGER NOT NULL,
            consumed_at INTEGER
        )
    """)


def downgrade() -> None:
    op.drop_table("admin_appointments")
