ALTER TABLE guild_settings ADD COLUMN IF NOT EXISTS mentorship_channel_id BIGINT;
ALTER TABLE mentorships ADD COLUMN IF NOT EXISTS discussion_thread_id BIGINT;
CREATE UNIQUE INDEX IF NOT EXISTS mentorships_discussion_thread_unique
    ON mentorships (discussion_thread_id) WHERE discussion_thread_id IS NOT NULL;
