-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 680: keep every kind of SMTP2Go event.
--
-- event_type only accepted seven fixed names, so events with any other name,
-- such as 'unsubscribe', could not be saved. The existing names are unchanged.

ALTER TABLE email_tracking_events
    MODIFY COLUMN event_type VARCHAR(50) NOT NULL COMMENT 'Type of tracking event';
