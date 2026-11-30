-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 589: when each RMM printer last printed a document, and who printed
-- it, read from the device's Windows print history (PrintService/Operational
-- event 307), plus whether that history could be read on the device's last scan.

ALTER TABLE rmm_printers ADD COLUMN IF NOT EXISTS last_used_at DATETIME NULL;
ALTER TABLE rmm_printers ADD COLUMN IF NOT EXISTS last_used_by VARCHAR(128) NULL;
ALTER TABLE rmm_printer_scans ADD COLUMN IF NOT EXISTS print_history VARCHAR(32) NULL;
