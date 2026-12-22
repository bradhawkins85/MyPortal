-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Knowledge base sections and blocks limited to one company were indexed as part
-- of the shared article. Where such restrictions are in use, hide the indexed
-- articles at once. Then queue every article, so the indexing task that runs each
-- minute rebuilds them without the restricted text.
UPDATE rag_chunks
SET is_active = 0
WHERE is_active = 1
  AND document_id IN (SELECT id FROM rag_documents WHERE source_type = 'knowledge_base')
  AND (
    EXISTS (SELECT 1 FROM knowledge_base_section_companies)
    OR EXISTS (SELECT 1 FROM knowledge_base_sections WHERE content LIKE '%<kb-if%')
    OR EXISTS (SELECT 1 FROM knowledge_base_articles WHERE content LIKE '%<kb-if%')
  );

UPDATE rag_index_outbox
SET status = 'pending', attempt_count = 0, priority = 0, available_at = CURRENT_TIMESTAMP
WHERE source_type = 'knowledge_base' AND action = 'upsert';
