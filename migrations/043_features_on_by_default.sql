-- Every bot feature is on by default (owner, 2026-12-13). "We miss you" DMs stay
-- off: unsolicited DMs once got the bot quarantined, so that needs its own decision. Server admins are told once what is running
-- and how to turn it off (guild_feature_notices), and marketplace listings still
-- need each author's one-tap consent before anyone outside Discord sees them.

ALTER TABLE guild_settings ALTER COLUMN presence_tracking_enabled SET DEFAULT TRUE;
ALTER TABLE guild_settings ALTER COLUMN bump_reminder_enabled SET DEFAULT TRUE;

-- Servers whose admins never changed a setting get the new default. One that an
-- admin turned off in the dashboard (audited as dashboard_settings_changed)
-- stays off.
UPDATE guild_settings gs SET
    presence_tracking_enabled = presence_tracking_enabled OR NOT EXISTS (
        SELECT 1 FROM audit_logs a WHERE a.action = 'dashboard_settings_changed' AND a.guild_id = gs.guild_id::text
          AND a.details -> 'changes' ? 'presence_tracking_enabled'),
    bump_reminder_enabled = bump_reminder_enabled OR NOT EXISTS (
        SELECT 1 FROM audit_logs a WHERE a.action = 'dashboard_settings_changed' AND a.guild_id = gs.guild_id::text
          AND a.details -> 'changes' ? 'bump_reminder_enabled');

-- One row per notice a server's admins were sent, so each is sent once.
CREATE TABLE IF NOT EXISTS guild_feature_notices (
    guild_id    BIGINT      NOT NULL,
    notice      TEXT        NOT NULL,
    destination TEXT        NOT NULL,
    sent_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (guild_id, notice)
);

-- The "Show this on veka.gg?" prompt under a member's post. Nothing about the
-- post is stored until its author agrees; this only remembers that they were
-- asked, so they are asked once.
CREATE TABLE IF NOT EXISTS marketplace_consent_prompts (
    message_id        BIGINT      PRIMARY KEY,
    guild_id          BIGINT      NOT NULL,
    channel_id        BIGINT      NOT NULL,
    author_id         BIGINT      NOT NULL,
    source_kind       TEXT        NOT NULL CHECK (source_kind IN ('forum', 'text')),
    prompt_message_id BIGINT,
    answer            TEXT        CHECK (answer IN ('yes', 'no')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    answered_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS marketplace_consent_prompts_open_idx
    ON marketplace_consent_prompts (created_at) WHERE answer IS NULL;

-- Communities a server's admins may send listings to (refreshed by the bot from core),
-- so the dashboard API, which never calls core, can offer the choice.
CREATE TABLE IF NOT EXISTS marketplace_core_communities (
    id           BOOLEAN     PRIMARY KEY DEFAULT TRUE CHECK (id),
    body         JSONB       NOT NULL,
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- A change a server's admins made to one channel in the dashboard. The bot applies it
-- through core (core owns bindings) and records the outcome.
CREATE TABLE IF NOT EXISTS marketplace_binding_requests (
    guild_id     BIGINT      NOT NULL,
    channel_id   BIGINT      NOT NULL,
    mode         TEXT        NOT NULL CHECK (mode IN ('forum', 'text')),
    body         JSONB       NOT NULL,
    requested_by BIGINT      NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    applied_at   TIMESTAMPTZ,
    error        TEXT,
    PRIMARY KEY (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS marketplace_binding_requests_pending_idx
    ON marketplace_binding_requests (requested_at) WHERE applied_at IS NULL;
