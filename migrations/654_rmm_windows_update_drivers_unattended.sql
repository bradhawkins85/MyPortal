-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 654: driver updates install unattended.
--
-- Windows Update reports driver offers as able to ask for user input, so scans
-- stored every missing driver as "Needs someone at the device" and they could
-- not be installed remotely. The scan no longer flags drivers; this clears the
-- flag on drivers already stored so they can be installed before the next scan.

UPDATE rmm_windows_updates SET is_interactive = 0 WHERE classification = 'Drivers' AND is_interactive = 1;
