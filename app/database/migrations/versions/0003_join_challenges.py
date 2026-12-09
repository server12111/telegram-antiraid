from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE join_challenges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL, update_id BIGINT NOT NULL,
            token TEXT UNIQUE NOT NULL, status TEXT NOT NULL,
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            UNIQUE(chat_id,update_id)
        )
    """)
    op.execute("CREATE INDEX challenges_by_chat ON join_challenges(chat_id,id DESC)")


def downgrade() -> None:
    op.drop_table("join_challenges")
