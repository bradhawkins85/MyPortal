-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Internal technician notes were indexed inside ticket search records that the
-- ticket's whole company may search. Hide those passages at once; the nightly
-- reconciliation then rebuilds each ticket record without them and indexes the
-- notes separately for super admins.
UPDATE rag_chunks
SET is_active = 0
WHERE is_active = 1
  AND chunk_text LIKE '[Section: Internal note%';
