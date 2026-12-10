from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE moderation_confirmations ADD COLUMN scan_job_id INTEGER
        REFERENCES scan_jobs(id) ON DELETE CASCADE
    """)


def downgrade() -> None:
    op.drop_column("moderation_confirmations", "scan_job_id")
