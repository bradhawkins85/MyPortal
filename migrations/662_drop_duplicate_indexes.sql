-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Indexes that repeat another one: every insert and update kept both.
-- Four copy the column's own unique index; the last two are the leading
-- column of the wider indexes added in 660.
DROP INDEX IF EXISTS idx_email_blocklist_email ON email_blocklist;
DROP INDEX IF EXISTS idx_reporting_queries_slug ON reporting_queries;
DROP INDEX IF EXISTS idx_subscription_categories_name ON subscription_categories;
DROP INDEX IF EXISTS idx_tag_slug ON tag_exclusions;
DROP INDEX IF EXISTS idx_notifications_user_id ON notifications;
DROP INDEX IF EXISTS idx_tickets_merged_into ON tickets;
