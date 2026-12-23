-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Indexes for counts and lists that scanned whole tables: ticket totals by
-- status, each user's unread and newest notifications, and recent webhook
-- deliveries.
CREATE INDEX IF NOT EXISTS idx_tickets_merged_status ON tickets (merged_into_ticket_id, status);
CREATE INDEX IF NOT EXISTS idx_notifications_user_read ON notifications (user_id, read_at);
CREATE INDEX IF NOT EXISTS idx_notifications_user_created ON notifications (user_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_webhook_events_updated_at ON webhook_events (updated_at);
