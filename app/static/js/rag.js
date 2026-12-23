(() => {
  const diagnostic = document.querySelector('[data-rag-diagnostics]');
  const root = document.querySelector('[data-rag-dashboard]');
  if (!root) return;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  const summary = root.querySelector('[data-rag-summary]');
  const matchingSummary = root.querySelector('[data-rag-matching-summary]');
  const sourcesBody = root.querySelector('[data-rag-sources]');
  const docsBody = root.querySelector('[data-rag-documents]');
  const jobsBody = root.querySelector('[data-rag-jobs]');
  const status = root.querySelector('[data-rag-status]');
  const fmt = (value) => value === null || value === undefined || value === '' ? '—' : value;
  const number = (value) => Number(value || 0).toLocaleString();
  const date = (value) => value ? (window.MyPortalTime.format(value) || value) : '—';
  const canStop = (status) => ['queued', 'running', 'cancelling'].includes(String(status || '').toLowerCase());
  const esc = (value) => String(fmt(value)).replace(/[&<>"]/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  function metric(label, value, hint, variant = 'neutral') {
    return `<article class="stat-strip__stat stat-strip__stat--${esc(variant)} rag-stat-strip__stat"><span class="stat-strip__stat-label">${esc(label)}</span><strong class="stat-strip__stat-value">${esc(value)}</strong><span class="rag-stat-strip__hint">${esc(hint)}</span></article>`;
  }
  function emptyRow(cols, text) { return `<tr><td colspan="${cols}" class="table__empty">${esc(text)}</td></tr>`; }
  let activeTicketId = null;
  async function loadDiagnostic(ticketId) {
    const message = diagnostic.querySelector('[data-rag-diagnostic-status]');
    message.textContent = `Loading ticket #${ticketId}…`;
    const res = await fetch(`/api/agent/rag/diagnostics/tickets/${encodeURIComponent(ticketId)}`, {headers: {'Accept': 'application/json'}});
    if (!res.ok) throw new Error('Unable to load ticket diagnostics');
    const data = await res.json(); activeTicketId = ticketId;
    diagnostic.querySelector('[data-rag-diagnostic-result]').hidden = false;
    const doc = data.document || {};
    diagnostic.querySelector('[data-rag-diagnostic-summary]').innerHTML = [
      metric('Indexed', data.indexed ? 'Yes' : 'No', data.ineligibility_reason || 'Document found', data.indexed ? 'success' : 'danger'),
      metric('Freshness', data.current ? 'Current' : 'Stale / unknown', date(doc.indexed_at), data.current ? 'success' : 'warning'),
      metric('Eligible', data.eligible ? 'Yes' : 'No', data.ineligibility_reason || 'Ready for matching', data.eligible ? 'success' : 'danger'),
      metric('Company scope', fmt(doc.company_id), esc(doc.permission_scope?.visibility || 'fail-closed'), 'info'),
      metric('Embedding', fmt(doc.embedding_model), `${(doc.chunks || []).length} section(s)`, 'neutral'),
    ].join('');
    diagnostic.querySelector('[data-rag-chunks]').innerHTML = (doc.chunks || []).map(row => `<tr><td>Section ${esc(row.chunk_index)}</td><td>${number(row.token_count)}</td><td>${number(row.character_count)}</td><td>${esc(row.embedding_model)}</td><td>${date(row.indexed_at)}</td><td><span class="status status--${row.is_active ? 'success' : 'neutral'}">${row.is_active ? 'Active' : 'Inactive'}</span></td></tr>`).join('') || emptyRow(6, 'No indexed sections.');
    diagnostic.querySelector('[data-rag-candidates]').innerHTML = (data.candidates || []).map(row => `<tr><td>${esc(row.title)}<br><small>${esc(row.source_type)}:${esc(row.source_id)}</small></td><td>${Number(row.semantic_score).toFixed(3)}</td><td>${Number(row.lexical_score).toFixed(3)}</td><td>${Number(row.metadata_score).toFixed(3)}</td><td>${Number(row.source_weight).toFixed(2)}</td><td>${Number(row.final_score).toFixed(3)}</td><td><span class="status status--${row.accepted ? 'success' : 'warning'}">${row.accepted ? 'Accepted' : 'Rejected'}</span><br><small>${esc(row.rejection_reason || row.applied_configuration)}</small></td></tr>`).join('') || emptyRow(7, 'No eligible candidates.');
    const queueRows = (data.queue || []).map(row => ({...row, display_status: row.status, score: null, reason: row.error_category ? `${row.error_category}; ${row.next_action}` : row.next_action, when: row.completed_at || row.started_at || row.created_at}));
    const relationRows = (data.relationships || []).map(row => ({...row, display_status: row.stale ? 'STALE' : row.match_status, score: row.relevance_score, model: row.evaluated_model, retry_count: null, reason: row.reason, when: row.evaluated_at}));
    diagnostic.querySelector('[data-rag-decisions]').innerHTML = [...queueRows, ...relationRows].map(row => `<tr><td>${esc(row.title)}<br><small>${esc(row.source_type)}:${esc(row.source_id)}</small></td><td><span class="status status--neutral">${esc(row.display_status)}</span></td><td>${row.score === null || row.score === undefined ? '—' : Number(row.score).toFixed(3)}</td><td>${esc(row.model)}</td><td>${fmt(row.retry_count)}</td><td>${esc(row.reason)}</td><td>${date(row.when)}</td></tr>`).join('') || emptyRow(7, 'No queued or completed decisions.');
    message.textContent = `Diagnostic loaded for ticket #${ticketId}. Indexed content is redacted.`;
  }
  async function diagnosticAction(action) {
    if (!activeTicketId) return;
    const message = diagnostic.querySelector('[data-rag-diagnostic-status]');
    message.textContent = `${action === 'reindex' ? 'Re-indexing document' : action === 'rebuild' ? 'Rebuilding relationships' : 'Retrying failed jobs'}…`;
    const path = action === 'reindex' ? 'reindex' : action === 'rebuild' ? 'relationships/rebuild' : 'relationships/retry';
    const res = await fetch(`/api/agent/rag/diagnostics/tickets/${encodeURIComponent(activeTicketId)}/${path}`, {method: 'POST', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error(`Unable to ${action}`);
    const result = await res.json();
    message.textContent = `Action completed: ${Object.entries(result).filter(([key]) => key !== 'status').map(([key, value]) => `${key.replaceAll('_', ' ')} ${value}`).join(', ')}.`;
    await loadDiagnostic(activeTicketId);
  }
  async function loadHealth() {
    status.textContent = 'Loading RAG statistics…';
    const [healthRes, matchingRes] = await Promise.all([
      fetch('/api/agent/rag/health', {headers: {'Accept': 'application/json'}}),
      fetch('/api/rag/relationships/metrics', {headers: {'Accept': 'application/json'}}),
    ]);
    if (!healthRes.ok) throw new Error(`Unable to load RAG health (HTTP ${healthRes.status})`);
    if (!matchingRes.ok) throw new Error('Unable to load matching statistics');
    const data = await healthRes.json();
    const matching = await matchingRes.json();
    summary.innerHTML = [
      metric('Active documents', number(data.documents), `${number(data.inactive_documents)} inactive`, 'total'),
      metric('Active chunks', number(data.chunks), `${number(data.stale_chunks)} stale chunks`, 'success'),
      metric('Indexed tokens', number(data.token_count), `${Number(data.avg_tokens_per_chunk || 0).toFixed(1)} avg/chunk`, 'info'),
      metric('Companies covered', number(data.company_count), `${number(data.model_count)} embedding model(s)`, 'neutral'),
      metric('First indexed', date(data.first_indexed_at), 'Oldest active document', 'warning'),
      metric('Last indexed', date(data.last_indexed_at), 'Newest active document', 'success'),
    ].join('');
    matchingSummary.innerHTML = [
      metric('Matched documents', number(matching.matched_documents), `${number(matching.positive_matches)} successful match(es)`, 'success'),
      metric('Pending matches', number(matching.pending_matches), 'Queued or currently processing', 'warning'),
      metric('Failed lookups', number(matching.failed_lookups), 'Exhausted retries and still failed', matching.failed_lookups ? 'danger' : 'neutral'),
      metric('Stored decisions', number(matching.total_stored_relationships), `${number(matching.stale_matches)} stale decision(s)`, 'info'),
      metric('Avg lookup time', `${Number(matching.average_evaluation_duration_ms || 0).toFixed(0)} ms`, 'Relationship evaluator runtime', 'neutral'),
      metric('Matching state', matching.matching_paused ? 'Paused' : 'Running', 'Pause suspends new matching work', matching.matching_paused ? 'warning' : 'success'),
    ].join('');
    sourcesBody.innerHTML = (data.sources || []).map((row) => `<tr><td>${esc(row.source_type)}</td><td>${number(row.count)}</td><td>${number(row.chunk_count)}</td><td>${number(row.token_count)}</td><td>${date(row.last_indexed_at)}</td></tr>`).join('') || emptyRow(5, 'No indexed sources yet.');
    docsBody.innerHTML = (data.recent_documents || []).map((row) => `<tr><td>${esc(row.title)}</td><td>${esc(row.source_type)}:${esc(row.source_id)}</td><td>${esc(row.company_id)}</td><td>${esc(row.embedding_model)}</td><td>${date(row.indexed_at)}</td></tr>`).join('') || emptyRow(5, 'No recent documents.');
    jobsBody.innerHTML = (data.recent_jobs || []).map((row) => {
      const action = canStop(row.status)
        ? `<button type="button" class="button button--small button--danger" data-rag-job-stop="${esc(row.id)}">Stop</button>`
        : '<span class="text-muted">—</span>';
      return `<tr><td>#${esc(row.id)}</td><td><span class="badge">${esc(row.status)}</span></td><td>${esc(row.message)}</td><td>${date(row.finished_at || row.created_at)}</td><td>${action}</td></tr>`;
    }).join('') || emptyRow(5, 'No indexing jobs yet.');
    status.textContent = `Last refreshed ${new Date().toLocaleTimeString()}`;
  }
  async function triggerIndex() {
    status.textContent = 'Queueing indexing job…';
    const res = await fetch('/api/agent/rag/index', {method: 'POST', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error('Unable to trigger indexing');
    const data = await res.json();
    status.textContent = `Indexing job #${data.job_id} queued.`;
    setTimeout(loadHealth, 1500);
  }
  async function stopJob(jobId) {
    if (!confirm(`Stop RAG indexing job #${jobId}?`)) return;
    status.textContent = `Requesting stop for indexing job #${jobId}…`;
    const res = await fetch(`/api/agent/rag/index/${encodeURIComponent(jobId)}/stop`, {method: 'POST', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error('Unable to stop indexing job');
    status.textContent = `Stop requested for indexing job #${jobId}.`;
    await loadHealth();
  }
  async function cleanupJobs() {
    if (!confirm('Remove completed, failed, and cancelled RAG indexing jobs from the job history?')) return;
    status.textContent = 'Cleaning up finished indexing jobs…';
    const res = await fetch('/api/agent/rag/index/jobs/finished', {method: 'DELETE', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error('Unable to cleanup indexing jobs');
    const data = await res.json();
    status.textContent = `Cleaned up ${number(data.deleted)} finished indexing job(s).`;
    await loadHealth();
  }
  async function setMatchingPaused(paused) {
    status.textContent = paused ? 'Pausing document matching…' : 'Resuming document matching…';
    const res = await fetch(`/api/agent/rag/matching/${paused ? 'pause' : 'resume'}`, {method: 'POST', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error(paused ? 'Unable to pause matching' : 'Unable to resume matching');
    status.textContent = paused ? 'Document matching paused.' : 'Document matching resumed.';
    await loadHealth();
  }
  async function cleanupStaleMatches() {
    if (!confirm('Delete stale RAG matches/decisions and reset abandoned matching work?')) return;
    status.textContent = 'Cleaning up stale matches and decisions…';
    const res = await fetch('/api/agent/rag/matching/stale', {method: 'DELETE', headers: {'Accept': 'application/json', 'X-CSRF-Token': csrf}});
    if (!res.ok) throw new Error('Unable to cleanup stale matches');
    const data = await res.json();
    status.textContent = `Deleted ${number(data.relationships_deleted)} stale decision(s), removed ${number(data.queue_deleted)} queue row(s), reset ${number(data.processing_reset)} processing row(s).`;
    await loadHealth();
  }
  root.querySelector('[data-rag-refresh]')?.addEventListener('click', () => loadHealth().catch(err => status.textContent = err.message));
  root.addEventListener('click', (event) => {
    const stopButton = event.target.closest('[data-rag-job-stop]');
    if (stopButton) stopJob(stopButton.getAttribute('data-rag-job-stop')).catch(err => status.textContent = err.message);
  });
  document.querySelector('[data-rag-index-trigger]')?.addEventListener('click', () => triggerIndex().catch(err => status.textContent = err.message));
  document.querySelector('[data-rag-jobs-cleanup]')?.addEventListener('click', () => cleanupJobs().catch(err => status.textContent = err.message));
  document.querySelector('[data-rag-matching-pause]')?.addEventListener('click', () => setMatchingPaused(true).catch(err => status.textContent = err.message));
  document.querySelector('[data-rag-matching-resume]')?.addEventListener('click', () => setMatchingPaused(false).catch(err => status.textContent = err.message));
  document.querySelector('[data-rag-matching-cleanup]')?.addEventListener('click', () => cleanupStaleMatches().catch(err => status.textContent = err.message));
  diagnostic.querySelector('[data-rag-diagnostic-form]')?.addEventListener('submit', event => { event.preventDefault(); const id = Number(new FormData(event.currentTarget).get('ticket_id')); if (Number.isInteger(id) && id > 0) loadDiagnostic(id).catch(err => diagnostic.querySelector('[data-rag-diagnostic-status]').textContent = err.message); });
  diagnostic.querySelector('[data-rag-reindex]')?.addEventListener('click', () => diagnosticAction('reindex').catch(err => diagnostic.querySelector('[data-rag-diagnostic-status]').textContent = err.message));
  diagnostic.querySelector('[data-rag-rebuild]')?.addEventListener('click', () => diagnosticAction('rebuild').catch(err => diagnostic.querySelector('[data-rag-diagnostic-status]').textContent = err.message));
  diagnostic.querySelector('[data-rag-retry]')?.addEventListener('click', () => diagnosticAction('retry').catch(err => diagnostic.querySelector('[data-rag-diagnostic-status]').textContent = err.message));
  document.querySelectorAll('[data-table-filter]').forEach(control => control.addEventListener('input', () => { const value = control.value.toLowerCase(); document.querySelectorAll(`#${control.dataset.tableFilter} tbody tr`).forEach(row => row.hidden = !row.textContent.toLowerCase().includes(value)); }));
  document.querySelectorAll('[data-sortable-table] [data-sort]').forEach(button => button.addEventListener('click', () => { const body = button.closest('table').tBodies[0]; const index = Number(button.dataset.sort); const rows = [...body.rows]; const direction = button.dataset.direction === 'asc' ? -1 : 1; button.dataset.direction = direction === 1 ? 'asc' : 'desc'; rows.sort((a, b) => a.cells[index].textContent.trim().localeCompare(b.cells[index].textContent.trim(), undefined, {numeric: true}) * direction).forEach(row => body.append(row)); }));
  loadHealth().catch(err => status.textContent = err.message);
})();
