-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- auth_method records how a session's owner signed in (password, passkey or
-- m365_sso; NULL for older sessions). confirmed_at is when they last proved who
-- they are again before a sensitive action, in UTC.
ALTER TABLE user_sessions
  ADD COLUMN IF NOT EXISTS auth_method VARCHAR(20) NULL;

ALTER TABLE user_sessions
  ADD COLUMN IF NOT EXISTS confirmed_at DATETIME NULL;
