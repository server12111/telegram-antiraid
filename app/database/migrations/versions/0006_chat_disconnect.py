from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat_disconnect_confirmations (
            chat_id BIGINT PRIMARY KEY NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            actor_id BIGINT NOT NULL,
            token TEXT NOT NULL,
            expires_at INTEGER NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE disconnected_chats (chat_id BIGINT PRIMARY KEY NOT NULL, disconnected_at INTEGER NOT NULL)
    """)


def downgrade() -> None:
    op.drop_table("disconnected_chats")
    op.drop_table("chat_disconnect_confirmations")
