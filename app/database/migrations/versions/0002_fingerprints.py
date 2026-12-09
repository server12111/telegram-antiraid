from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE profile_fingerprints (
            job_id INTEGER NOT NULL, user_id BIGINT NOT NULL,
            sha256 TEXT NOT NULL, phash TEXT NOT NULL, dhash TEXT NOT NULL,
            PRIMARY KEY(job_id,user_id), FOREIGN KEY(job_id,user_id)
                REFERENCES scan_members(job_id,user_id) ON DELETE CASCADE
        )
    """)
    op.execute(
        "CREATE TABLE runtime_state (key TEXT PRIMARY KEY NOT NULL, value INTEGER NOT NULL)"
    )


def downgrade() -> None:
    op.drop_table("runtime_state")
    op.drop_table("profile_fingerprints")
