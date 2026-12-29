-- 046: people who left, kept apart from the choices members make themselves. A row lives at most 90 days and goes
-- as soon as the person stops these messages or comes back. Idempotent.

CREATE TABLE IF NOT EXISTS dm_departures (
    guild_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    joined_at TIMESTAMPTZ,
    left_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- Set when their one message is used up, and at once for people who were kicked or banned.
    used_at TIMESTAMPTZ,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_dm_departures_user ON dm_departures (user_id);
CREATE INDEX IF NOT EXISTS idx_dm_departures_left ON dm_departures (left_at);

-- Rows that 045 wrote for departures were not a member's choice, and may include people who were kicked.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = 'dm_preferences' AND column_name = 'left_at') THEN
        DELETE FROM dm_preferences WHERE left_at IS NOT NULL AND stopped_at IS NULL;
    END IF;
END $$;
ALTER TABLE dm_preferences DROP COLUMN IF EXISTS include_after_leaving;
ALTER TABLE dm_preferences DROP COLUMN IF EXISTS left_at;
