from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE risk_assessments ADD COLUMN source_message_id BIGINT")
    op.execute("ALTER TABLE risk_assessments ADD COLUMN source_domain TEXT")
    op.execute("""
        CREATE TABLE moderation_confirmations (
            token TEXT PRIMARY KEY NOT NULL,
            chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            target_id BIGINT NOT NULL, actor_id BIGINT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('ban','remove','unban')),
            review_id INTEGER REFERENCES risk_assessments(id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL, consumed_at INTEGER
        )
    """)
    op.execute(
        "CREATE INDEX moderation_confirmations_actor ON moderation_confirmations(chat_id,actor_id)"
    )


def downgrade() -> None:
    op.drop_table("moderation_confirmations")
    op.drop_column("risk_assessments", "source_domain")
    op.drop_column("risk_assessments", "source_message_id")
