from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE scan_progress ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
    )
    op.execute("""
        CREATE TABLE campaign_requests (
            id INTEGER PRIMARY KEY,
            chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            actor_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            campaign_id INTEGER REFERENCES advertising_campaigns(id) ON DELETE CASCADE,
            created_at INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','done','failed','unknown')),
            UNIQUE(actor_id,message_id)
        )
    """)
    op.execute(
        "CREATE INDEX campaign_requests_created ON campaign_requests(created_at)"
    )


def downgrade() -> None:
    op.drop_table("campaign_requests")
    op.drop_column("scan_progress", "revision")
