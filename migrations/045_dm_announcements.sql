-- 045: DM announcements. Current members are on by default (owner decision 2026-12-29) and can stop at any
-- time; being contacted after leaving is a separate choice. Idempotent.

-- One row per member who made a choice; no row means the default (on while in the server).
-- guild_id 0 is "every server". A server row beats the "every server" row.
CREATE TABLE IF NOT EXISTS dm_preferences (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    stopped_at TIMESTAMPTZ,
    include_after_leaving BOOLEAN NOT NULL DEFAULT FALSE,
    left_at TIMESTAMPTZ,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, user_id),
    CHECK (stopped_at IS NULL OR NOT include_after_leaving)
);
CREATE INDEX IF NOT EXISTS idx_dm_preferences_user ON dm_preferences (user_id);
CREATE INDEX IF NOT EXISTS idx_dm_preferences_left ON dm_preferences (guild_id, left_at) WHERE left_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS dm_campaigns (
    id SERIAL PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    created_by BIGINT,
    source VARCHAR(20) NOT NULL DEFAULT 'discord' CHECK (source IN ('discord', 'dashboard')),
    audience VARCHAR(20) NOT NULL CHECK (audience IN ('members', 'role', 'inactive', 'former')),
    role_id BIGINT,
    inactive_days INTEGER CHECK (inactive_days BETWEEN 7 AND 365),
    title VARCHAR(200) NOT NULL,
    body VARCHAR(2000) NOT NULL,
    link_url VARCHAR(500),
    post_channel_id BIGINT,
    post_claimed_at TIMESTAMPTZ,
    posted_at TIMESTAMPTZ,
    status VARCHAR(24) NOT NULL DEFAULT 'requested' CHECK (status IN
        ('requested', 'awaiting_confirmation', 'running', 'paused', 'completed', 'cancelled', 'failed')),
    error VARCHAR(40),
    matched INTEGER NOT NULL DEFAULT 0,
    reachable INTEGER NOT NULL DEFAULT 0,
    sent INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    unreachable INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    stops INTEGER NOT NULL DEFAULT 0,
    stops_acknowledged INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '15 minutes',
    started_at TIMESTAMPTZ,
    first_dispatch_at TIMESTAMPTZ,
    last_dispatch_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    CHECK ((audience = 'role') = (role_id IS NOT NULL)),
    CHECK ((audience = 'inactive') = (inactive_days IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_dm_campaigns_guild ON dm_campaigns (guild_id, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dm_campaigns_active ON dm_campaigns (guild_id)
    WHERE status IN ('requested', 'awaiting_confirmation', 'running', 'paused');

CREATE TABLE IF NOT EXISTS dm_campaign_recipients (
    campaign_id INTEGER NOT NULL REFERENCES dm_campaigns(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    status VARCHAR(12) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unreachable', 'skipped')),
    reason VARCHAR(40),
    stopped_after BOOLEAN NOT NULL DEFAULT FALSE,
    attempted_at TIMESTAMPTZ,
    PRIMARY KEY (campaign_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_dm_recipients_open ON dm_campaign_recipients (campaign_id, status)
    WHERE status IN ('pending', 'sending');
CREATE INDEX IF NOT EXISTS idx_dm_recipients_user ON dm_campaign_recipients (user_id);

-- Every attempt, kept 48 h. The daily budget reads this, so erasing or cancelling never refunds capacity.
CREATE TABLE IF NOT EXISTS dm_dispatch_log (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS idx_dm_dispatch_log_time ON dm_dispatch_log (attempted_at);
CREATE INDEX IF NOT EXISTS idx_dm_dispatch_log_user ON dm_dispatch_log (user_id, attempted_at);

-- One row: a bot-wide stop after Discord pushes back. Only a bot operator can lift it.
CREATE TABLE IF NOT EXISTS dm_dispatch_state (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    hold_reason VARCHAR(40),
    held_at TIMESTAMPTZ
);
INSERT INTO dm_dispatch_state (id) VALUES (1) ON CONFLICT DO NOTHING;
