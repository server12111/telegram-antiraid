from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = """
CREATE TABLE users (
    id BIGINT PRIMARY KEY NOT NULL, started_at INTEGER NOT NULL
);
CREATE TABLE chats (
    id BIGINT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    username TEXT, connected_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE chat_admins (
    chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE chat_settings (
    chat_id BIGINT PRIMARY KEY NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'monitoring', paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE chat_members (
    chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, status TEXT NOT NULL, is_bot INTEGER NOT NULL,
    joined_at INTEGER, seen_at INTEGER NOT NULL, last_update INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE member_events (
    id INTEGER PRIMARY KEY, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    update_id BIGINT NOT NULL, user_id BIGINT NOT NULL, happened_at INTEGER NOT NULL,
    kind TEXT NOT NULL, source TEXT, link_hash TEXT,
    UNIQUE(chat_id, update_id)
);
CREATE INDEX member_events_traffic ON member_events(chat_id, kind, happened_at);
CREATE INDEX member_events_user ON member_events(chat_id, user_id, happened_at);
CREATE INDEX member_events_campaign ON member_events(chat_id, link_hash, user_id);
CREATE TABLE detected_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, created_at INTEGER NOT NULL, window_seconds INTEGER NOT NULL,
    observed INTEGER NOT NULL, baseline REAL, status TEXT NOT NULL DEFAULT 'new',
    UNIQUE(chat_id, kind, created_at)
);
CREATE INDEX incident_chat_date ON detected_incidents(chat_id, kind, created_at);
CREATE TABLE scan_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    requested_by BIGINT NOT NULL, status TEXT NOT NULL, created_at INTEGER NOT NULL,
    finished_at INTEGER, expected_count INTEGER, error TEXT
);
CREATE UNIQUE INDEX scan_one_open ON scan_jobs(chat_id)
    WHERE status IN ('queued', 'running', 'paused');
CREATE TABLE scan_progress (
    job_id INTEGER PRIMARY KEY REFERENCES scan_jobs(id) ON DELETE CASCADE,
    page_offset INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE scan_members (
    job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, joined_at INTEGER, deleted INTEGER NOT NULL, is_bot INTEGER NOT NULL,
    contacted_profile INTEGER NOT NULL, assessment TEXT NOT NULL, reasons TEXT NOT NULL,
    PRIMARY KEY(job_id, user_id)
);
CREATE INDEX scan_join_dates ON scan_members(job_id, joined_at);
CREATE TABLE detection_clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
    bucket INTEGER NOT NULL, size INTEGER NOT NULL, suspicious INTEGER NOT NULL,
    UNIQUE(job_id, bucket)
);
CREATE TABLE risk_assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, update_id BIGINT NOT NULL, created_at INTEGER NOT NULL,
    account_risk INTEGER NOT NULL, confidence TEXT NOT NULL, evidence TEXT NOT NULL,
    algorithm TEXT NOT NULL, action TEXT NOT NULL, UNIQUE(chat_id, update_id)
);
CREATE INDEX assessments_chat ON risk_assessments(chat_id, created_at);
CREATE TABLE moderation_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, actor_id BIGINT, action TEXT NOT NULL, reason TEXT NOT NULL,
    action_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL, created_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX moderation_chat_time ON moderation_actions(chat_id, created_at);
CREATE TABLE whitelists (
    chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE advertising_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    name TEXT NOT NULL, starts_at INTEGER NOT NULL, ends_at INTEGER NOT NULL,
    expected_growth INTEGER NOT NULL, CHECK(ends_at > starts_at)
);
CREATE TABLE invite_links (
    campaign_id INTEGER PRIMARY KEY REFERENCES advertising_campaigns(id) ON DELETE CASCADE,
    link TEXT, link_hash TEXT NOT NULL UNIQUE, revoked_at INTEGER
);
CREATE TABLE feedback_labels (
    id INTEGER PRIMARY KEY, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    scope TEXT NOT NULL, subject_id BIGINT NOT NULL, label TEXT NOT NULL,
    actor_id BIGINT NOT NULL, created_at INTEGER NOT NULL,
    UNIQUE(chat_id, scope, subject_id, actor_id)
);
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL, message TEXT NOT NULL, ref_kind TEXT NOT NULL, ref_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', next_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user_id, ref_kind, ref_id)
);
CREATE INDEX notification_queue ON notifications(status, next_at, id);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    actor_id BIGINT, action TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX audit_chat_time ON audit_logs(chat_id, created_at);
CREATE TABLE behavior_events (
    chat_id BIGINT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    update_id BIGINT NOT NULL, user_id BIGINT NOT NULL, content_hash TEXT NOT NULL,
    happened_at INTEGER NOT NULL, PRIMARY KEY (chat_id, update_id)
);
CREATE INDEX behavior_window ON behavior_events(chat_id, content_hash, happened_at, user_id);
"""


def upgrade() -> None:
    connection = op.get_bind()
    for statement in SCHEMA.split(";"):
        if statement.strip():
            connection.exec_driver_sql(statement)


def downgrade() -> None:
    for table in reversed(
        [
            "users",
            "chats",
            "chat_admins",
            "chat_settings",
            "chat_members",
            "member_events",
            "detected_incidents",
            "scan_jobs",
            "scan_progress",
            "scan_members",
            "detection_clusters",
            "risk_assessments",
            "moderation_actions",
            "whitelists",
            "advertising_campaigns",
            "invite_links",
            "feedback_labels",
            "notifications",
            "audit_logs",
            "behavior_events",
        ]
    ):
        op.drop_table(table)
