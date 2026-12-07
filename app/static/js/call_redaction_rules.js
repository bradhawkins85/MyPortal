/*
 * Redaction rules on the Call Recordings page (super admins): list, add with
 * a preview of what would be removed, turn on/off, remove, and apply rules to
 * past transcriptions in the background.
 *
 * Markup: the "Redaction rules" card in admin/call_recordings.html and the
 * modals in admin/_call_redaction_rule_modals.html.
 */
(function () {
  'use strict';

  const KIND_LABELS = {
    phrase: 'Exact words',
    context: 'After certain words',
    shape: 'Pattern anywhere',
  };
  const POLL_MS = 4000;

  function helpers() {
    const shared = window.MyPortalTranscriptRedaction && window.MyPortalTranscriptRedaction._internal;
    return shared || {
      textShape: (text) => text,
      shapeIsDistinctive: () => true,
      markerFor: () => '[REDACTED INFORMATION]',
    };
  }

  function readCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) return meta.content;
    const match = document.cookie.match(/(?:^|;\s*)myportal_session_csrf=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function toast(message, variant) {
    if (window.__portalToast && typeof window.__portalToast.show === 'function') {
      window.__portalToast.show(message, { variant });
    }
  }

  async function api(method, url, body) {
    const options = {
      method,
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-CSRF-Token': readCsrfToken() },
    };
    if (body !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    const response = await fetch(url, options);
    if (response.status === 204) return null;
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      let detail = data && data.detail;
      if (Array.isArray(detail)) detail = detail.map((item) => item.msg).join(' ');
      throw new Error(typeof detail === 'string' && detail ? detail : 'Something went wrong. Try again.');
    }
    return data;
  }

  function utc(value) {
    if (!value) return null;
    const normalised = /Z|[+-]\d{2}:\d{2}$/.test(value) ? value : `${value}Z`;
    const date = new Date(normalised);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function timeElement(value) {
    const span = document.createElement('span');
    const date = utc(value);
    span.dataset.utc = value;
    span.textContent = date ? date.toLocaleString() : value;
    return span;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  /** Render a preview response into `container`. */
  function renderMatches(container, preview) {
    container.replaceChildren();
    container.hidden = false;
    const summary = el('p', 'trx-matches__summary');
    if (!preview.recordings) {
      summary.textContent = `Nothing in the ${preview.scanned.toLocaleString()} stored transcriptions matches. `
        + 'New calls will still be checked.';
      container.append(summary);
      return;
    }
    summary.textContent = `Found in ${preview.recordings.toLocaleString()} of ${preview.scanned.toLocaleString()} `
      + `stored transcriptions (${preview.matches.toLocaleString()} `
      + `${preview.matches === 1 ? 'match' : 'matches'}). Each becomes ${preview.marker}.`;
    container.append(summary);
    if (preview.truncated) {
      container.append(el('p', 'trx-step__help', `Showing the newest ${preview.results.length} calls.`));
    }
    const list = el('ul', 'trx-matches__list');
    preview.results.forEach((result) => {
      const item = el('li', 'trx-matches__item');
      const meta = el('p', 'trx-matches__meta');
      meta.append(document.createTextNode(`Recording #${result.recording_id}`));
      if (result.call_date) {
        meta.append(document.createTextNode(' · '));
        meta.append(timeElement(result.call_date));
      }
      if (result.phone_number) meta.append(document.createTextNode(` · ${result.phone_number}`));
      if (result.linked_ticket_id) {
        meta.append(document.createTextNode(' · '));
        const link = el('a', '', `Ticket #${result.linked_ticket_id}`);
        link.href = `/admin/tickets/${encodeURIComponent(result.linked_ticket_id)}`;
        meta.append(link);
      }
      if (result.match_count > result.snippets.length) {
        meta.append(document.createTextNode(` · ${result.match_count} matches`));
      }
      item.append(meta);
      const speakers = (text) => text.replace(/\*\*(Caller|Callee):\*\*/gi, '$1:');
      result.snippets.forEach((snippet) => {
        const line = el('p', 'trx-matches__snippet');
        line.append(document.createTextNode(speakers(snippet.before)));
        const removed = el('del', 'trx-matches__removed', snippet.match);
        removed.title = 'Will be removed';
        const added = el('ins', 'trx-matches__marker', snippet.marker);
        line.append(removed, added, document.createTextNode(speakers(snippet.after)));
        item.append(line);
      });
      list.append(item);
    });
    container.append(list);
  }

  function init() {
    const section = document.querySelector('[data-trx-rules]');
    if (!section) return null;
    const statusEl = section.querySelector('[data-trx-rules-status]');
    const runEl = section.querySelector('[data-trx-rules-run]');
    const list = section.querySelector('[data-trx-rules-list]');
    const toolbar = section.querySelector('[data-trx-rules-toolbar]');
    const search = section.querySelector('[data-trx-rules-search]');
    const noResults = section.querySelector('[data-trx-rules-no-results]');
    const applyButton = section.querySelector('[data-trx-rules-apply]');
    const addButton = section.querySelector('[data-trx-rule-add]');

    const ruleModal = document.querySelector('[data-trx-rule-modal]');
    const form = ruleModal.querySelector('[data-trx-rule-form]');
    const textInput = form.querySelector('#trx-rule-text');
    const textLabel = form.querySelector('[data-trx-rule-text-label]');
    const textHelp = form.querySelector('[data-trx-rule-text-help]');
    const keywordField = form.querySelector('[data-trx-rule-keyword-field]');
    const keywordInput = form.querySelector('#trx-rule-keyword');
    const labelField = form.querySelector('[data-trx-rule-label-field]');
    const labelInput = form.querySelector('#trx-rule-label');
    const summaryEl = form.querySelector('[data-trx-rule-summary]');
    const previewButton = form.querySelector('[data-trx-rule-preview]');
    const matchesEl = form.querySelector('[data-trx-rule-matches]');
    const saveButtons = Array.from(form.querySelectorAll('[data-trx-rule-save]'));
    const formErrors = {};
    form.querySelectorAll('[data-trx-rule-error]').forEach((node) => {
      formErrors[node.dataset.trxRuleError] = node;
    });

    const matchesModal = document.querySelector('[data-trx-matches-modal]');
    const matchesBody = matchesModal.querySelector('[data-trx-matches-body]');
    const matchesSubtitle = matchesModal.querySelector('[data-trx-matches-subtitle]');
    const matchesApply = matchesModal.querySelector('[data-trx-matches-apply]');

    let rules = [];
    let pollTimer = null;
    let lastTrigger = null;
    let busy = false;
    let dirty = false;

    // --- Run status ------------------------------------------------------

    function renderRun(run) {
      if (!run) {
        runEl.hidden = true;
        applyButton.disabled = false;
        return;
      }
      runEl.hidden = false;
      runEl.replaceChildren();
      runEl.className = 'trx-rules__run';
      if (run.status === 'running') {
        runEl.classList.add('trx-rules__run--active');
        runEl.append(document.createTextNode('Applying rules to past transcriptions… started '));
        runEl.append(timeElement(run.started_at));
        applyButton.disabled = true;
        return;
      }
      applyButton.disabled = false;
      if (run.status === 'completed') {
        runEl.append(document.createTextNode('Last applied to past transcriptions '));
        runEl.append(timeElement(run.finished_at || run.started_at));
        const changed = run.rows_changed || 0;
        runEl.append(document.createTextNode(
          changed ? `: ${changed.toLocaleString()} ${changed === 1 ? 'record' : 'records'} updated.` : ': nothing needed changing.',
        ));
      } else if (run.status === 'interrupted') {
        runEl.classList.add('trx-rules__run--warning');
        runEl.textContent = 'The last run applying rules to past transcriptions stopped before it finished. Apply again to complete it.';
      } else {
        runEl.classList.add('trx-rules__run--warning');
        runEl.append(document.createTextNode('Applying rules to past transcriptions did not fully finish '));
        runEl.append(timeElement(run.finished_at || run.started_at));
        runEl.append(document.createTextNode(`. ${run.error || ''} Apply again to retry.`));
      }
    }

    async function loadRun() {
      try {
        const run = await api('GET', '/api/call-recordings/redaction-rules/runs/latest');
        renderRun(run);
        clearTimeout(pollTimer);
        if (run && run.status === 'running') {
          pollTimer = setTimeout(loadRun, POLL_MS);
        }
      } catch (error) {
        console.error('Unable to load redaction run status:', error);
      }
    }

    async function applyRules() {
      // eslint-disable-next-line no-alert
      if (!window.confirm('Apply every active rule to all stored call transcriptions and their copies in tickets? Hidden text cannot be restored.')) {
        return;
      }
      applyButton.disabled = true;
      try {
        renderRun(await api('POST', '/api/call-recordings/redaction-rules/apply'));
        toast('Applying rules to past transcriptions in the background.', 'success');
        clearTimeout(pollTimer);
        pollTimer = setTimeout(loadRun, POLL_MS);
      } catch (error) {
        applyButton.disabled = false;
        toast(error.message, 'error');
      }
    }

    // --- Rule list -------------------------------------------------------

    function filterRules() {
      const term = search.value.trim().toLowerCase();
      let visible = 0;
      list.querySelectorAll('[data-trx-rule-item]').forEach((item) => {
        const show = !term || item.dataset.search.includes(term);
        item.hidden = !show;
        if (show) visible += 1;
      });
      noResults.hidden = visible > 0 || !rules.length;
    }

    function renderRules() {
      list.replaceChildren();
      toolbar.hidden = rules.length < 2;
      if (!rules.length) {
        statusEl.textContent = 'No rules yet. Add a rule here, or choose Redact on a line of any transcription and ask MyPortal to learn from it.';
        list.hidden = true;
        noResults.hidden = true;
        return;
      }
      const active = rules.filter((rule) => rule.enabled).length;
      statusEl.textContent = `${rules.length} ${rules.length === 1 ? 'rule' : 'rules'}, ${active} active.`;
      rules.forEach((rule) => {
        const item = el('li', rule.enabled ? 'trx-rules__item' : 'trx-rules__item trx-rules__item--off');
        item.dataset.trxRuleItem = String(rule.id);
        item.dataset.search = [rule.description, rule.marker, rule.label, rule.keyword, rule.created_by_name]
          .filter(Boolean).join(' ').toLowerCase();
        const body = el('div', 'trx-rules__body');
        body.append(el('p', 'trx-rules__description', rule.description));
        const chips = el('p', 'trx-rules__chips');
        chips.append(el('span', 'status status--info', rule.marker));
        chips.append(el('span', 'status status--neutral', KIND_LABELS[rule.kind] || rule.kind));
        chips.append(el('span', 'status status--neutral', rule.source_recording_id
          ? `Learned from recording #${rule.source_recording_id}`
          : 'Added by an admin'));
        if (!rule.enabled) chips.append(el('span', 'status status--warning', 'Off'));
        const meta = el('p', 'trx-rules__meta text-muted');
        meta.append(document.createTextNode(`By ${rule.created_by_name || 'unknown'}`));
        if (rule.created_at) {
          meta.append(document.createTextNode(' · '));
          meta.append(timeElement(rule.created_at));
        }
        body.append(chips, meta);

        const actions = el('div', 'trx-rules__item-actions');
        const preview = el('button', 'button button--ghost button--small', 'Preview');
        preview.type = 'button';
        preview.setAttribute('aria-haspopup', 'dialog');
        preview.setAttribute('aria-controls', 'trx-matches-modal');
        preview.setAttribute('aria-label', `Preview what “${rule.description}” would remove`);
        preview.addEventListener('click', () => previewSaved(rule, preview));
        const toggle = el('button', 'button button--ghost button--small', rule.enabled ? 'Turn off' : 'Turn on');
        toggle.type = 'button';
        toggle.setAttribute('aria-pressed', rule.enabled ? 'true' : 'false');
        toggle.setAttribute('aria-label', `${rule.enabled ? 'Turn off' : 'Turn on'} “${rule.description}”`);
        toggle.addEventListener('click', () => setEnabled(rule, !rule.enabled, toggle));
        const remove = el('button', 'button button--ghost button--small', 'Remove');
        remove.type = 'button';
        remove.setAttribute('aria-label', `Remove “${rule.description}”`);
        remove.addEventListener('click', () => removeRule(rule, remove));
        actions.append(preview, toggle, remove);
        item.append(body, actions);
        list.append(item);
      });
      list.hidden = false;
      filterRules();
    }

    async function loadRules() {
      try {
        rules = await api('GET', '/api/call-recordings/redaction-rules');
        renderRules();
      } catch (error) {
        console.error('Unable to load redaction rules:', error);
        statusEl.textContent = 'Redaction rules could not be loaded.';
        list.hidden = true;
      }
    }

    async function setEnabled(rule, enabled, button) {
      button.disabled = true;
      try {
        await api('PATCH', `/api/call-recordings/redaction-rules/${rule.id}`, { enabled });
        toast(enabled ? 'Rule turned on.' : 'Rule turned off. Text already hidden stays hidden.', 'success');
        await loadRules();
      } catch (error) {
        button.disabled = false;
        toast(error.message, 'error');
      }
    }

    async function removeRule(rule, button) {
      // eslint-disable-next-line no-alert
      if (!window.confirm('Remove this rule? Text already hidden stays hidden.')) return;
      button.disabled = true;
      try {
        await api('DELETE', `/api/call-recordings/redaction-rules/${rule.id}`);
        toast('Rule removed.', 'success');
        await loadRules();
      } catch (error) {
        button.disabled = false;
        toast(error.message, 'error');
      }
    }

    // --- Preview of a saved rule ------------------------------------------

    function openModal(modal, trigger) {
      lastTrigger = trigger || null;
      modal.hidden = false;
      modal.classList.add('is-visible');
    }

    function closeModal(modal) {
      modal.hidden = true;
      modal.classList.remove('is-visible');
      if (lastTrigger && document.contains(lastTrigger)) lastTrigger.focus();
      lastTrigger = null;
    }

    async function previewSaved(rule, trigger) {
      matchesSubtitle.textContent = `${rule.description} → ${rule.marker}`;
      matchesBody.replaceChildren(el('p', 'text-muted', 'Checking stored transcriptions…'));
      matchesApply.hidden = !rule.enabled;
      openModal(matchesModal, trigger);
      matchesModal.querySelector('.modal__close').focus();
      try {
        renderMatches(matchesBody, await api('POST', `/api/call-recordings/redaction-rules/${rule.id}/preview`));
      } catch (error) {
        matchesBody.replaceChildren(el('p', 'trx-error', error.message));
      }
    }

    matchesModal.querySelectorAll('[data-trx-matches-close]').forEach((button) => {
      button.addEventListener('click', () => closeModal(matchesModal));
    });
    matchesApply.addEventListener('click', async () => {
      closeModal(matchesModal);
      await applyRules();
    });

    // --- Add rule ----------------------------------------------------------

    function choice(name) {
      const input = form.querySelector(`input[name="${name}"]:checked`);
      return input ? input.value : '';
    }

    function setFormError(name, message) {
      const node = formErrors[name];
      if (!node) return;
      node.textContent = message || '';
      node.hidden = !message;
    }

    function definition() {
      const category = choice('category');
      const kind = choice('kind');
      return {
        kind,
        category,
        label: category === 'other' ? labelInput.value.trim() : null,
        text: textInput.value.trim(),
        keyword: kind === 'context' ? keywordInput.value.trim() : null,
      };
    }

    function markStale() {
      if (!matchesEl.hidden) {
        matchesEl.replaceChildren(el('p', 'text-muted', 'The rule has changed. Preview again to see what it would remove.'));
      }
    }

    function renderForm() {
      const { textShape, shapeIsDistinctive, markerFor } = helpers();
      const value = definition();
      const marker = markerFor(value.category, value.label);
      const shape = value.text ? textShape(value.text) : '';
      keywordField.hidden = value.kind !== 'context';
      labelField.hidden = value.category !== 'other';
      if (value.kind === 'phrase') {
        textLabel.textContent = 'Words to hide';
        textHelp.textContent = 'Matched in any letter case. MyPortal keeps only a fingerprint of these words, never the words themselves.';
      } else {
        textLabel.textContent = 'An example';
        textHelp.textContent = shape
          ? `Shape: ${shape} (A is a letter, 9 a digit). Only the shape is saved, not the example.`
          : 'Type an example, such as AB-12345. Only its pattern of letters and digits is saved.';
      }

      let summary = 'Fill in what to look for.';
      let valid = Boolean(value.text);
      if (value.kind === 'phrase' && value.text) {
        summary = `These exact words become ${marker} in every transcription.`;
      } else if (value.kind === 'context' && value.text) {
        summary = value.keyword
          ? `Text shaped like ${shape} said soon after “${value.keyword}” becomes ${marker}. Lengths can vary a little.`
          : 'Enter the words said just before it.';
        valid = Boolean(value.keyword);
      } else if (value.kind === 'shape' && value.text) {
        if (shapeIsDistinctive(shape)) {
          summary = `Anything shaped exactly like ${shape} becomes ${marker}, wherever it appears.`;
        } else {
          summary = `${shape} is too common to hide everywhere: it needs at least 4 digits and 8 letters or digits. Use “Text after certain words” instead.`;
          valid = false;
        }
      }
      summaryEl.textContent = summary;
      previewButton.disabled = !valid || busy;
      saveButtons.forEach((button) => { button.disabled = !valid || busy; });
      form.querySelectorAll('.trx-choice').forEach((card) => {
        const input = card.querySelector('input');
        card.classList.toggle('is-selected', Boolean(input && input.checked));
      });
    }

    function openAddRule(trigger) {
      form.reset();
      dirty = false;
      busy = false;
      matchesEl.hidden = true;
      matchesEl.replaceChildren();
      Object.keys(formErrors).forEach((name) => setFormError(name, ''));
      renderForm();
      openModal(ruleModal, trigger);
      form.querySelector('input[name="kind"]:checked').focus();
    }

    function closeAddRule() {
      // eslint-disable-next-line no-alert
      if (dirty && !busy && !window.confirm('Discard this rule? It has not been saved.')) return;
      dirty = false;
      closeModal(ruleModal);
    }

    form.addEventListener('input', () => {
      dirty = true;
      setFormError('text', '');
      setFormError('form', '');
      markStale();
      renderForm();
    });
    form.addEventListener('change', () => {
      dirty = true;
      markStale();
      renderForm();
    });
    ruleModal.querySelectorAll('[data-trx-rule-close]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.preventDefault();
        closeAddRule();
      });
    });

    previewButton.addEventListener('click', async () => {
      busy = true;
      renderForm();
      previewButton.setAttribute('aria-busy', 'true');
      matchesEl.hidden = false;
      matchesEl.replaceChildren(el('p', 'text-muted', 'Checking stored transcriptions…'));
      try {
        renderMatches(matchesEl, await api('POST', '/api/call-recordings/redaction-rules/preview', definition()));
      } catch (error) {
        matchesEl.hidden = true;
        setFormError('text', error.message);
      } finally {
        busy = false;
        previewButton.removeAttribute('aria-busy');
        renderForm();
      }
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (busy) return;
      const apply = Boolean(event.submitter && event.submitter.value === 'apply');
      if (apply) {
        // eslint-disable-next-line no-alert
        if (!window.confirm('Save this rule and apply every active rule to all stored transcriptions and their ticket copies? Hidden text cannot be restored.')) {
          return;
        }
      }
      busy = true;
      renderForm();
      try {
        const result = await api('POST', '/api/call-recordings/redaction-rules', { ...definition(), apply });
        dirty = false;
        busy = false;
        closeModal(ruleModal);
        toast(apply ? 'Rule saved. Applying rules to past transcriptions in the background.' : 'Rule saved. It applies to transcriptions as they are shown and saved.', 'success');
        await loadRules();
        if (result && result.run) {
          renderRun(result.run);
          clearTimeout(pollTimer);
          pollTimer = setTimeout(loadRun, POLL_MS);
        }
      } catch (error) {
        setFormError('form', error.message);
      } finally {
        busy = false;
        renderForm();
      }
    });

    addButton.addEventListener('click', () => openAddRule(addButton));
    applyButton.addEventListener('click', applyRules);
    search.addEventListener('input', filterRules);

    loadRules();
    loadRun();

    return {
      reload() {
        loadRules();
        loadRun();
      },
    };
  }

  function start() {
    const controller = init();
    if (controller) window.MyPortalRedactionRules = controller;
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
