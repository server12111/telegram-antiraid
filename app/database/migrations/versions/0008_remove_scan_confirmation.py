from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM moderation_confirmations WHERE scan_job_id IS NOT NULL")
    op.drop_column("moderation_confirmations", "scan_job_id")
    op.execute("""
        UPDATE scan_members SET assessment='allow',reasons='[]'
        WHERE assessment='review' AND reasons IN (
            '["Метки Telegram: SCAM"]', '["Метки Telegram: FAKE"]',
            '["Метки Telegram: SCAM, FAKE"]'
        )
    """)
    op.execute("""
        UPDATE detection_clusters SET suspicious=(
            SELECT count(*) FROM scan_members m WHERE m.job_id=detection_clusters.job_id
            AND m.joined_at>=detection_clusters.bucket AND m.joined_at<detection_clusters.bucket+300
            AND m.assessment='review'
        )
    """)
    op.execute("DELETE FROM detection_clusters WHERE suspicious<2")


def downgrade() -> None:
    op.execute("""
        ALTER TABLE moderation_confirmations ADD COLUMN scan_job_id INTEGER
        REFERENCES scan_jobs(id) ON DELETE CASCADE
    """)
