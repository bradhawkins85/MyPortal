const pageData = JSON.parse(document.getElementById('tray-configuration-form-data').textContent);

(function () {
  const builder = document.querySelector('[data-menu-node-builder]');
  if (!builder) return;

  const listEl = document.getElementById('menu-node-list');
  const addBtn = document.getElementById('menu-node-add');
  const jsonToggleBtn = document.getElementById('menu-node-toggle-json');
  const jsonPanel = document.getElementById('menu-node-json-panel');
  const jsonInput = document.getElementById('config-payload');
  const applyJsonBtn = document.getElementById('menu-node-apply-json');
  const errorEl = document.getElementById('menu-node-error');
  const MAX_LEVEL = 6;
  // These align with app.schemas.tray.TrayMenuNode Field(max_length=...).
  const LABEL_MAX = 200;
  const URL_MAX = 500;
  const NAME_MAX = 128;
  const DEFAULT_MENU_LABEL = 'Menu';
  const SERVICE_STATUS_URL_VARIABLE = '{{service_status_url}}';
  const TRMM_SCRIPTS = pageData.trmmScripts;
  const RMM_SCRIPTS = pageData.rmmScripts;
  const TRAY_COMPANIES = pageData.companies;
  let menuConfig = {};
  try {
    menuConfig = JSON.parse(document.getElementById('tray-config-targeting-config').textContent || '{}');
  } catch (error) {
    // The rule editor loads the field catalogue through the API instead.
  }
  const TARGETING_FIELDS = menuConfig.fields || [];

  async function targetingApi(url, options) {
    const token = document.querySelector('meta[name="csrf-token"]');
    const form = document.getElementById('tray-config-form');
    const init = Object.assign({ credentials: 'same-origin' }, options || {});
    init.headers = { Accept: 'application/json' };
    if (init.body) {
      init.body = JSON.stringify(init.body);
      init.headers['Content-Type'] = 'application/json';
    }
    if (init.method && init.method !== 'GET') {
      init.headers['X-CSRF-Token'] = token ? token.getAttribute('content') : ((form && form.querySelector('[name="csrf_token"]')) || {}).value || '';
    }
    const response = await fetch(url, init);
    let data = {};
    try { data = await response.json(); } catch (error) { data = {}; }
    if (!response.ok) {
      const failure = new Error(typeof data.detail === 'string' ? data.detail : 'Request failed (' + response.status + ').');
      failure.data = data;
      throw failure;
    }
    return data;
  }

  function isRuleTree(value) {
    return Boolean(value) && typeof value === 'object' && !Array.isArray(value) && Array.isArray(value.children);
  }

  // The rule editor (rmm_targeting.js) loads deferred, after this script, so
  // each item's editor is created on first use. Until then the item keeps
  // the rules it was saved with.
  function ensureTargeting(row) {
    if (row._targeting || !window.MyPortalRmmTargeting) return row._targeting || null;
    const host = row.querySelector('[data-rmm-rules-field]');
    row._targeting = window.MyPortalRmmTargeting.create({
      host: host,
      fields: TARGETING_FIELDS,
      api: targetingApi,
      previewUrl: '/api/tray/admin/configs/targeting/preview',
      fieldsUrl: '/api/tray/admin/configs/targeting/fields',
      getContext: () => {
        const scope = document.getElementById('config-scope');
        const ref = document.getElementById('config-scope-ref');
        return {
          scope: scope ? scope.value : 'global',
          scope_ref_id: ref && ref.value ? Number(ref.value) : null
        };
      }
    });
    row._targeting.setRules(row._pendingRules || null);
    return row._targeting;
  }

  function rowRules(row) {
    if (!row.querySelector('[data-node-rules-toggle]').checked) return null;
    return row._targeting ? row._targeting.getRules() : (row._pendingRules || null);
  }

  function updateRulesVisibility(row) {
    const on = row.querySelector('[data-node-rules-toggle]').checked;
    row.querySelector('[data-rmm-rules-field]').hidden = !on;
    const badge = row.querySelector('[data-node-rules-badge]');
    if (badge) badge.hidden = !on;
    if (on && !row.querySelector('[data-node-body]').hidden) ensureTargeting(row);
  }

  const NODE_TYPES = [
    'label',
    'app_version',
    'link',
    'service_status',
    'submenu',
    'display_text',
    'env_var',
    'open_chat',
    'submit_ticket',
    ...(menuConfig.allowSyncroTicket !== false ? ['submit_syncro_ticket'] : []),
    ...(menuConfig.allowTrmmScript !== false ? ['TRMM_Script'] : []),
    'rmm_script',
    'scan_network',
    'refresh_config',
    'refresh_signatures',
    'separator',
    'quit'
  ];

  function escapeHtml(value) {
    return String(value || '').replace(/[&<>"']/g, (char) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;'
    }[char]));
  }

  function getSelectedScript(row) {
    const scriptID = Number(row.querySelector('[data-node-script-id]').value) || 0;
    return TRMM_SCRIPTS.find((script) => Number(script.id) === scriptID) || null;
  }

  function getSelectedRmmScript(row) {
    const scriptID = Number(row.querySelector('[data-node-rmm-script-id]').value) || 0;
    return RMM_SCRIPTS.find((script) => Number(script.id) === scriptID) || null;
  }

  function rmmScriptOptionLabel(script) {
    const name = String(script.name || ('Script #' + script.id));
    return script.folder ? `${script.folder} / ${name}` : name;
  }

  function newNodeID() {
    const bytes = new Uint8Array(8);
    window.crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  // Inputs for the selected RMM script's parameters and environment
  // variables, keyed like the RMM run form (param:Name / env:NAME).
  function renderRmmFields(row, entries) {
    const container = row.querySelector('[data-node-rmm-fields]');
    const script = getSelectedRmmScript(row);
    container.innerHTML = '';
    if (!script || !Array.isArray(script.fields) || !script.fields.length) {
      container.hidden = !script;
      if (script) container.innerHTML = '<p class="form-help">This script has no parameters to set.</p>';
      return;
    }
    container.hidden = false;
    script.fields.forEach((field, index) => {
      const inputId = `${row.dataset.rowId}-rmm-field-${index}`;
      const wrap = document.createElement('div');
      wrap.className = 'form-field';
      const label = document.createElement('label');
      label.className = 'form-label';
      label.htmlFor = inputId;
      label.textContent = `${field.kind === 'env' ? 'Env' : 'Parameter'}: ${field.name}${field.mandatory ? ' *' : ''}`;
      let input;
      const fieldType = String(field.type || 'string');
      const choices = fieldType === 'choice' ? (field.choices || []) : (fieldType === 'boolean' || fieldType === 'switch') ? ['true', 'false'] : null;
      if (choices) {
        input = document.createElement('select');
        [''].concat(choices.map(String)).forEach((choice) => {
          const option = document.createElement('option');
          option.value = choice;
          option.textContent = choice || (field.default !== null && field.default !== undefined ? `Default (${field.default})` : 'Not set');
          input.appendChild(option);
        });
      } else {
        input = document.createElement('input');
        input.type = field.sensitive ? 'password' : 'text';
        input.autocomplete = 'off';
        if (field.default !== null && field.default !== undefined && field.default !== '') {
          input.placeholder = `Default: ${field.default}`;
        }
      }
      input.className = 'form-input';
      input.id = inputId;
      input.dataset.rmmFieldKey = field.key;
      const value = entries && Object.prototype.hasOwnProperty.call(entries, field.key) ? String(entries[field.key]) : '';
      if (choices && value && !choices.map(String).includes(value)) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = value;
        input.appendChild(option);
      }
      input.value = value;
      wrap.appendChild(label);
      wrap.appendChild(input);
      const helpText = [field.help, field.sensitive ? 'Saved with this configuration; a company variable keeps the secret out of it.' : ''].filter(Boolean).join(' ');
      if (helpText) {
        const help = document.createElement('p');
        help.className = 'form-help';
        help.textContent = helpText;
        wrap.appendChild(help);
      }
      container.appendChild(wrap);
    });
  }

  function readRmmEntries(row) {
    const entries = {};
    row.querySelectorAll('[data-rmm-field-key]').forEach((input) => {
      if (input.value !== '') entries[input.dataset.rmmFieldKey] = input.value;
    });
    return entries;
  }

  function parseCompanyIDs(value) {
    const seen = new Set();
    return String(value || '')
      .split(',')
      .map((part) => Number.parseInt(part.trim(), 10))
      .filter((id) => {
        if (!Number.isInteger(id) || id <= 0 || seen.has(id)) return false;
        seen.add(id);
        return true;
      });
  }

  function getCompanyName(companyID) {
    const company = TRAY_COMPANIES.find((candidate) => Number(candidate.id) === Number(companyID));
    return company ? String(company.name || `Company #${companyID}`) : `Unknown company #${companyID}`;
  }

  function createCompanySelectOptions(selectedCompanyIDs = []) {
    const selectedValue = Array.isArray(selectedCompanyIDs) ? selectedCompanyIDs.join(',') : selectedCompanyIDs;
    const selectedSet = new Set(parseCompanyIDs(selectedValue));
    const knownIDs = new Set(TRAY_COMPANIES.map((company) => Number(company.id)));
    const options = TRAY_COMPANIES.map((company) => {
      const id = Number(company.id);
      const label = escapeHtml(String(company.name || `Company #${id}`));
      const selected = selectedSet.has(id) ? ' selected' : '';
      return `<option value="${id}"${selected}>${label}</option>`;
    });

    selectedSet.forEach((id) => {
      if (knownIDs.has(id)) return;
      options.push(`<option value="${id}" selected>${escapeHtml(getCompanyName(id))}</option>`);
    });

    return options.join('');
  }

  function getSelectedCompanyIDs(selectEl) {
    return parseCompanyIDs(Array.from(selectEl.selectedOptions).map((option) => option.value).join(','));
  }

  function setSelectedCompanyIDs(selectEl, companyIDs) {
    const selectedIDs = parseCompanyIDs(Array.isArray(companyIDs) ? companyIDs.join(',') : companyIDs);
    selectEl.innerHTML = createCompanySelectOptions(selectedIDs);
  }

  function showError(message) {
    if (!errorEl) return;
    if (!message) {
      errorEl.hidden = true;
      errorEl.textContent = '';
      return;
    }
    errorEl.hidden = false;
    errorEl.textContent = message;
  }

  let syncScheduled = false;
  let rowCounter = 0;

  function scheduleSyncJsonFromRows() {
    if (syncScheduled) return;
    syncScheduled = true;
    window.requestAnimationFrame(() => {
      syncScheduled = false;
      syncJsonFromRows();
    });
  }

  function setFieldVisibility(row) {
    const type = row.querySelector('[data-node-type]').value;
    row.querySelector('[data-wrap-url]').hidden = type !== 'link' && type !== 'service_status';
    const urlInput = row.querySelector('[data-node-url]');
    if (type === 'service_status') {
      urlInput.value = SERVICE_STATUS_URL_VARIABLE;
      urlInput.readOnly = true;
    } else {
      urlInput.readOnly = false;
    }
    row.querySelector('[data-wrap-name]').hidden = type !== 'env_var';
    row.querySelector('[data-wrap-text]').hidden = type !== 'display_text';
    row.querySelector('[data-wrap-script]').hidden = type !== 'TRMM_Script';
    row.querySelector('[data-wrap-rmm-script]').hidden = type !== 'rmm_script';
    row.querySelector('[data-wrap-color]').hidden = type === 'separator';
  }

  function getSummaryText(row) {
    const type = row.querySelector('[data-node-type]').value;
    if (type === 'separator') return '— separator —';
    if (type === 'app_version') {
      const label = row.querySelector('[data-node-label]').value.trim();
      return label ? `${label} (app version)` : 'Version (app version)';
    }
    if (type === 'env_var') {
      const name = row.querySelector('[data-node-name]').value.trim();
      return name || '(no name)';
    }
    if (type === 'TRMM_Script') {
      const script = getSelectedScript(row);
      return script ? script.name : '(no TRMM script selected)';
    }
    if (type === 'rmm_script') {
      const label = row.querySelector('[data-node-label]').value.trim();
      const script = getSelectedRmmScript(row);
      return label || (script ? script.name : '(no RMM script selected)');
    }
    const label = row.querySelector('[data-node-label]').value.trim();
    return label || '(no label)';
  }

  function updateSummary(row) {
    const summaryEl = row.querySelector('[data-node-summary]');
    const badgeEl = row.querySelector('[data-node-type-badge]');
    if (summaryEl) summaryEl.textContent = getSummaryText(row);
    if (badgeEl) badgeEl.textContent = row.querySelector('[data-node-type]').value;
  }

  function getRowLevel(row) {
    return Math.max(0, Math.min(MAX_LEVEL, Number(row.querySelector('[data-node-level]').value) || 0));
  }

  function updateRowIndent(row) {
    const level = getRowLevel(row);
    row.dataset.nodeLevel = String(level);
    row.style.marginInlineStart = level ? `calc(${level} * 1.5rem)` : '0';
    row.style.borderInlineStart = level ? '3px solid var(--color-primary, #2563eb)' : '';
    row.style.width = level ? `calc(100% - (${level} * 1.5rem))` : '100%';
    const levelBadge = row.querySelector('[data-node-level-badge]');
    if (levelBadge) levelBadge.textContent = `Level ${level}`;
  }

  function updateAllRowIndents() {
    Array.from(listEl.children).forEach(updateRowIndent);
  }

  function createRow(node = {}, level = 0, expanded = false) {
    const rowId = `menu-node-${rowCounter++}`;
    const row = document.createElement('div');
    row.className = 'card card--panel';
    row.dataset.rowId = rowId;
    row.dataset.nodeId = node.node_id || newNodeID();
    row.style.padding = '0.75rem';
    row.style.transition = 'margin-inline-start 0.16s ease, width 0.16s ease';
    row.innerHTML = `
      <div data-node-header style="display:flex; align-items:center; gap:0.5rem; cursor:pointer; user-select:none;">
        <button type="button" class="button button--ghost" data-collapse-toggle aria-expanded="${expanded}" aria-label="${expanded ? 'Collapse node' : 'Expand node'}" style="padding:0.25rem 0.5rem; min-width:2rem; flex-shrink:0;">${expanded ? '▼' : '▶'}</button>
        <span data-node-summary style="font-weight:500; flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></span>
        <span data-node-rules-badge class="status status--warning" style="font-size:0.75em; flex-shrink:0;" hidden>Device rules</span>
        <span data-node-level-badge style="font-size:0.75em; opacity:0.65; flex-shrink:0;"></span>
        <span data-node-type-badge style="font-size:0.75em; opacity:0.6; flex-shrink:0;"></span>
      </div>
      <div data-node-body ${expanded ? '' : 'hidden'}>
        <div class="form-row" style="margin-top:0.5rem;">
          <div class="form-field" style="max-width:8rem;">
            <label class="form-label" for="${rowId}-level">Level</label>
            <input class="form-input" id="${rowId}-level" data-node-level type="number" min="0" max="${MAX_LEVEL}" value="${Math.max(0, Math.min(MAX_LEVEL, Number(level) || 0))}" />
          </div>
          <div class="form-field">
            <label class="form-label" for="${rowId}-type">Type</label>
            <select class="form-input" id="${rowId}-type" data-node-type>
              ${NODE_TYPES.map((type) => `<option value="${type}">${type === 'service_status' ? 'Service Status' : type === 'rmm_script' ? 'rmm_script (MyPortal RMM)' : type}</option>`).join('')}
            </select>
          </div>
          <div class="form-field">
            <label class="form-label" for="${rowId}-label">Label</label>
            <input class="form-input" id="${rowId}-label" data-node-label maxlength="${LABEL_MAX}" />
          </div>
        </div>
        <div class="form-row">
          <div class="form-field" data-wrap-url>
            <label class="form-label" for="${rowId}-url">URL</label>
            <input class="form-input" id="${rowId}-url" data-node-url maxlength="${URL_MAX}" placeholder="https://..." />
          </div>
          <div class="form-field" data-wrap-name>
            <label class="form-label" for="${rowId}-name">Env var name</label>
            <input class="form-input" id="${rowId}-name" data-node-name maxlength="${NAME_MAX}" placeholder="USERNAME" />
          </div>
          <div class="form-field" data-wrap-text>
            <label class="form-label" for="${rowId}-text">Display text (HTML)</label>
            <textarea class="form-input" id="${rowId}-text" data-node-text rows="2"></textarea>
          </div>
          <div class="form-field" data-wrap-script>
            <label class="form-label" for="${rowId}-script">Tactical RMM script</label>
            <select class="form-input" id="${rowId}-script" data-node-script-id>
              <option value="">Select a TRMM script…</option>
              ${TRMM_SCRIPTS.map((script) => `<option value="${Number(script.id)}">${escapeHtml(script.name || ('Script #' + script.id))}</option>`).join('')}
            </select>
          </div>
        </div>
        <div class="form-stack" data-wrap-rmm-script>
          <div class="form-row">
            <div class="form-field">
              <label class="form-label" for="${rowId}-rmm-script">MyPortal RMM script</label>
              <select class="form-input" id="${rowId}-rmm-script" data-node-rmm-script-id>
                <option value="">Select an RMM script…</option>
                ${RMM_SCRIPTS.map((script) => `<option value="${Number(script.id)}">${escapeHtml(rmmScriptOptionLabel(script))}</option>`).join('')}
              </select>
            </div>
            <div class="form-field form-field--checkbox">
              <label>
                <input type="checkbox" data-node-confirm />
                Ask the user before running
              </label>
            </div>
          </div>
          <div class="form-row" data-node-rmm-fields hidden></div>
        </div>
        <div class="form-row">
          <div class="form-field">
            <label class="form-label" for="${rowId}-visible-companies">Show only for companies</label>
            <select class="form-input" id="${rowId}-visible-companies" data-node-visible-company-ids multiple size="6"></select>
            <p class="form-help">Leave empty to show for every company unless hidden below. Search to add companies.</p>
          </div>
          <div class="form-field">
            <label class="form-label" for="${rowId}-hidden-companies">Hide for companies</label>
            <select class="form-input" id="${rowId}-hidden-companies" data-node-hidden-company-ids multiple size="6"></select>
            <p class="form-help">Select companies where this menu item should be suppressed.</p>
          </div>
        </div>
        <div class="form-stack" data-rmm-page>
          <label class="checkbox"><input type="checkbox" data-node-rules-toggle /><span>Only show on devices that match rules</span></label>
          <section class="rmm-targeting" data-rmm-rules-field hidden aria-labelledby="${rowId}-rules-title">
            <h4 class="rmm-subheading" id="${rowId}-rules-title" tabindex="-1">Device rules</h4>
            <p class="form-help">The same rules as RMM checks: installed software, location, company tags, custom fields and more. AND needs every condition to match; OR needs any one. Devices that do not match never see this item, and a submenu left empty is hidden.</p>
            <div data-rmm-rule-builder></div>
            <p class="form-help form-help--error" data-rmm-error="target_rules" role="alert" hidden></p>
            <div class="rmm-targeting__preview-tools">
              <button type="button" class="button button--secondary button--small" data-rmm-rules-preview>Preview matching devices</button>
              <p class="form-help">Uses this configuration's scope. Matches update as inventory changes.</p>
            </div>
            <p class="form-help" data-rmm-rules-preview-status role="status" aria-live="polite"></p>
            <div class="rmm-targeting__results table-wrapper" data-rmm-rules-preview-results hidden>
              <table class="table">
                <caption class="visually-hidden">Devices currently matching the rules</caption>
                <thead><tr><th scope="col">Device</th><th scope="col">Company</th></tr></thead>
                <tbody data-rmm-rules-preview-agents></tbody>
              </table>
            </div>
          </section>
        </div>
        <div class="form-row">
          <div class="form-field" data-wrap-color style="max-width:12rem;">
            <label class="form-label" for="${rowId}-color">Text color</label>
            <div style="display:flex; align-items:center; gap:0.5rem;">
              <input type="color" id="${rowId}-color" data-node-color style="width:3rem; height:2rem; padding:0.1rem; border:1px solid var(--color-border, #ccc); border-radius:4px; cursor:pointer;" />
              <button type="button" class="button button--ghost" data-action-clear-color style="padding:0.25rem 0.5rem; font-size:0.8em;">Clear</button>
              <span data-node-color-preview style="font-size:0.8em; opacity:0.7;"></span>
            </div>
          </div>
        </div>
        <div class="form-actions" style="justify-content:flex-start; gap:0.5rem;">
          <button type="button" class="button button--ghost" data-action-up aria-label="Move this node up">Move up</button>
          <button type="button" class="button button--ghost" data-action-down aria-label="Move this node down">Move down</button>
          <button type="button" class="button button--ghost" data-action-clone aria-label="Clone this node">Clone</button>
          <button type="button" class="button button--danger" data-action-remove aria-label="Remove this node">Remove</button>
        </div>
      </div>
    `;

    const typeEl = row.querySelector('[data-node-type]');
    typeEl.value = NODE_TYPES.includes(node.type) ? node.type : 'label';
    row.querySelector('[data-node-label]').value = node.label || '';
    row.querySelector('[data-node-url]').value = node.url || '';
    row.querySelector('[data-node-name]').value = node.name || '';
    row.querySelector('[data-node-text]').value = node.text || '';
    if (node.type === 'TRMM_Script') row.querySelector('[data-node-script-id]').value = node.script_id || '';
    if (node.type === 'rmm_script') {
      const rmmSelect = row.querySelector('[data-node-rmm-script-id]');
      rmmSelect.value = node.script_id || '';
      if (node.script_id && rmmSelect.value !== String(node.script_id)) {
        // Keep a script that is no longer synced so saving does not drop it.
        const option = document.createElement('option');
        option.value = String(node.script_id);
        option.textContent = `${node.script_name || ('Script #' + node.script_id)} (no longer available)`;
        rmmSelect.appendChild(option);
        rmmSelect.value = String(node.script_id);
      }
      row.querySelector('[data-node-confirm]').checked = Boolean(node.confirm);
    }
    renderRmmFields(row, node.entries || {});
    row.querySelector('[data-node-rmm-script-id]').addEventListener('change', () => {
      renderRmmFields(row, readRmmEntries(row));
    });
    setSelectedCompanyIDs(row.querySelector('[data-node-visible-company-ids]'), node.visible_company_ids);
    setSelectedCompanyIDs(row.querySelector('[data-node-hidden-company-ids]'), node.hidden_company_ids);
    row._pendingRules = isRuleTree(node.target_rules) ? JSON.parse(JSON.stringify(node.target_rules)) : null;
    row.querySelector('[data-node-rules-toggle]').checked = Boolean(row._pendingRules);
    row.querySelector('[data-node-rules-toggle]').addEventListener('change', () => updateRulesVisibility(row));
    row.querySelector('[data-rmm-rules-field]').addEventListener('rmm:rules-change', scheduleSyncJsonFromRows);

    const colorEl = row.querySelector('[data-node-color]');
    const colorPreview = row.querySelector('[data-node-color-preview]');
    // data-node-color tracks whether a color has been explicitly set.
    // An empty string means "no color" (use OS default).
    colorEl.dataset.active = node.color ? '1' : '0';
    if (node.color) {
      colorEl.value = node.color;
      colorPreview.textContent = node.color;
    } else {
      colorPreview.textContent = '(default)';
    }

    function updateColorPreview() {
      if (colorEl.dataset.active === '1') {
        colorPreview.textContent = colorEl.value;
      } else {
        colorPreview.textContent = '(default)';
      }
    }

    colorEl.addEventListener('input', () => {
      colorEl.dataset.active = '1';
      updateColorPreview();
      scheduleSyncJsonFromRows();
    });

    row.querySelector('[data-action-clear-color]').addEventListener('click', (e) => {
      e.stopPropagation();
      colorEl.dataset.active = '0';
      updateColorPreview();
      scheduleSyncJsonFromRows();
    });

    updateSummary(row);
    updateRowIndent(row);
    updateRulesVisibility(row);

    const toggleBtn = row.querySelector('[data-collapse-toggle]');
    const body = row.querySelector('[data-node-body]');
    const header = row.querySelector('[data-node-header]');

    function toggleCollapse() {
      const isExpanded = !body.hidden;
      body.hidden = isExpanded;
      toggleBtn.setAttribute('aria-expanded', String(!isExpanded));
      toggleBtn.setAttribute('aria-label', isExpanded ? 'Expand node' : 'Collapse node');
      toggleBtn.textContent = isExpanded ? '▶' : '▼';
      if (!isExpanded) updateRulesVisibility(row);
    }

    toggleBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleCollapse();
    });
    header.addEventListener('click', () => toggleCollapse());

    row.addEventListener('input', () => {
      setFieldVisibility(row);
      updateSummary(row);
      updateRowIndent(row);
      scheduleSyncJsonFromRows();
    });
    row.addEventListener('change', () => {
      setFieldVisibility(row);
      updateSummary(row);
      updateRowIndent(row);
      scheduleSyncJsonFromRows();
    });
    row.querySelector('[data-action-remove]').addEventListener('click', (e) => {
      e.stopPropagation();
      row.remove();
      updateMoveButtons();
      syncJsonFromRows();
    });
    row.querySelector('[data-action-up]').addEventListener('click', (e) => {
      e.stopPropagation();
      const prev = row.previousElementSibling;
      if (prev) listEl.insertBefore(row, prev);
      updateMoveButtons();
      syncJsonFromRows();
    });
    row.querySelector('[data-action-down]').addEventListener('click', (e) => {
      e.stopPropagation();
      const next = row.nextElementSibling;
      if (next) listEl.insertBefore(next, row);
      updateMoveButtons();
      syncJsonFromRows();
    });
    row.querySelector('[data-action-clone]').addEventListener('click', (e) => {
      e.stopPropagation();
      const cloneData = readRow(row);
      cloneData.node_id = '';
      const clone = createRow(cloneData, cloneData.level, true);
      row.insertAdjacentElement('afterend', clone);
      updateMoveButtons();
      syncJsonFromRows();
    });

    setFieldVisibility(row);
    return row;
  }

  function flattenNodes(nodes, level = 0, rows = []) {
    (Array.isArray(nodes) ? nodes : []).forEach((node) => {
      const candidate = (node && typeof node === 'object') ? node : {};
      let type = (typeof candidate.type === 'string' && NODE_TYPES.includes(candidate.type)) ? candidate.type : 'label';
      if (type === 'link' && candidate.url === SERVICE_STATUS_URL_VARIABLE) type = 'service_status';
      const rest = {
        type,
        label: typeof candidate.label === 'string' ? candidate.label : '',
        url: typeof candidate.url === 'string' ? candidate.url : '',
        name: typeof candidate.name === 'string' ? candidate.name : '',
        text: typeof candidate.text === 'string' ? candidate.text : '',
        color: typeof candidate.color === 'string' ? candidate.color : '',
        script_id: Number(candidate.script_id) || 0,
        script_name: typeof candidate.script_name === 'string' ? candidate.script_name : '',
        node_id: typeof candidate.node_id === 'string' ? candidate.node_id : '',
        confirm: candidate.confirm === true,
        entries: (candidate.entries && typeof candidate.entries === 'object' && !Array.isArray(candidate.entries)) ? candidate.entries : {},
        visible_company_ids: parseCompanyIDs(candidate.visible_company_ids),
        hidden_company_ids: parseCompanyIDs(candidate.hidden_company_ids),
        target_rules: isRuleTree(candidate.target_rules) ? candidate.target_rules : null
      };
      rows.push({ node: rest, level });
      const children = Array.isArray(candidate.children) ? candidate.children : [];
      if (children.length) {
        flattenNodes(children, level + 1, rows);
      }
    });
    return rows;
  }

  function updateMoveButtons() {
    const rows = Array.from(listEl.children);
    rows.forEach((row, index) => {
      const upBtn = row.querySelector('[data-action-up]');
      const downBtn = row.querySelector('[data-action-down]');
      if (upBtn) upBtn.disabled = index === 0;
      if (downBtn) downBtn.disabled = index === rows.length - 1;
    });
    updateAllRowIndents();
  }

  function appendDefaultRow() {
    listEl.appendChild(createRow({ type: 'label', label: DEFAULT_MENU_LABEL }, 0, true));
    updateMoveButtons();
  }

  function readRow(row) {
    const colorEl = row.querySelector('[data-node-color]');
    const type = row.querySelector('[data-node-type]').value;
    const rmmScript = getSelectedRmmScript(row);
    const rmmScriptID = Number(row.querySelector('[data-node-rmm-script-id]').value) || 0;
    const rmmScriptOption = row.querySelector('[data-node-rmm-script-id]').selectedOptions[0];
    return {
      level: getRowLevel(row),
      type,
      label: row.querySelector('[data-node-label]').value.trim(),
      url: row.querySelector('[data-node-url]').value.trim(),
      name: row.querySelector('[data-node-name]').value.trim(),
      text: row.querySelector('[data-node-text]').value.trim(),
      color: (colorEl && colorEl.dataset.active === '1') ? colorEl.value.trim() : '',
      script_id: type === 'rmm_script' ? rmmScriptID : (Number(row.querySelector('[data-node-script-id]').value) || 0),
      script_name: type === 'rmm_script' ? (rmmScript ? String(rmmScript.name || '') : (rmmScriptOption && rmmScriptID ? rmmScriptOption.textContent.replace(/ \(no longer available\)$/, '') : '')) : '',
      node_id: row.dataset.nodeId,
      confirm: row.querySelector('[data-node-confirm]').checked,
      entries: readRmmEntries(row),
      visible_company_ids: getSelectedCompanyIDs(row.querySelector('[data-node-visible-company-ids]')),
      hidden_company_ids: getSelectedCompanyIDs(row.querySelector('[data-node-hidden-company-ids]')),
      target_rules: rowRules(row)
    };
  }

  function readRows() {
    return Array.from(listEl.children).map(readRow);
  }

  function buildNodesFromRows(rows) {
    const roots = [];
    const lastAtLevel = [];
    let missingParentCount = 0;
    rows.forEach((row) => {
      const node = { type: row.type === 'service_status' ? 'link' : row.type };
      if (row.label) node.label = row.label;
      if (row.type === 'service_status') node.url = SERVICE_STATUS_URL_VARIABLE;
      else if (row.url) node.url = row.url;
      if (row.name) node.name = row.name;
      if (row.text) node.text = row.text;
      if (row.color) node.color = row.color;
      if (row.visible_company_ids.length) node.visible_company_ids = row.visible_company_ids;
      if (row.hidden_company_ids.length) node.hidden_company_ids = row.hidden_company_ids;
      if (row.target_rules) node.target_rules = row.target_rules;
      if (row.type === 'TRMM_Script') {
        if (row.script_id) node.script_id = row.script_id;
        const script = TRMM_SCRIPTS.find((candidate) => Number(candidate.id) === Number(row.script_id));
        if (script && script.name) node.script_name = String(script.name).slice(0, LABEL_MAX);
      }
      if (row.type === 'rmm_script') {
        if (row.script_id) node.script_id = row.script_id;
        if (row.script_name) node.script_name = row.script_name.slice(0, LABEL_MAX);
        node.node_id = row.node_id;
        if (row.confirm) node.confirm = true;
        if (Object.keys(row.entries).length) node.entries = row.entries;
      }
      let parent = null;
      for (let level = row.level - 1; level >= 0; level -= 1) {
        const candidate = lastAtLevel[level];
        if (candidate && candidate.type === 'submenu') {
          parent = candidate;
          break;
        }
      }
      if (parent) {
        if (!Array.isArray(parent.children)) parent.children = [];
        parent.children.push(node);
      } else {
        if (row.level > 0) missingParentCount += 1;
        roots.push(node);
      }
      lastAtLevel[row.level] = node;
      lastAtLevel.length = row.level + 1;
    });
    if (missingParentCount > 0) {
      showError(`Warning: ${missingParentCount} node(s) have level > 0 but no preceding submenu parent. They will appear at the top level.`);
    }
    return roots;
  }

  function syncJsonFromRows() {
    showError('');
    const payload = buildNodesFromRows(readRows());
    const next = JSON.stringify(payload, null, 2);
    if (jsonInput.value !== next) {
      jsonInput.value = next;
      // Lets the settings workspace track unsaved menu changes.
      jsonInput.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  function loadJsonIntoRows(rawJson) {
    let parsed;
    try {
      parsed = JSON.parse(rawJson || '[]');
      if (!Array.isArray(parsed)) {
        throw new Error('Menu nodes must be a JSON array.');
      }
    } catch (err) {
      showError(err.message || 'Invalid JSON.');
      return false;
    }

    listEl.innerHTML = '';
    const flattened = flattenNodes(parsed);
    if (!flattened.length) {
      appendDefaultRow();
    } else {
      flattened.forEach((entry) => listEl.appendChild(createRow(entry.node, entry.level)));
      updateMoveButtons();
    }
    syncJsonFromRows();
    return true;
  }

  addBtn.addEventListener('click', () => {
    listEl.appendChild(createRow({ type: 'label' }, 0, true));
    updateMoveButtons();
    syncJsonFromRows();
  });

  jsonToggleBtn.addEventListener('click', () => {
    const isOpen = !jsonPanel.hidden;
    jsonPanel.hidden = isOpen;
    jsonToggleBtn.setAttribute('aria-expanded', String(!isOpen));
  });

  applyJsonBtn.addEventListener('click', () => {
    loadJsonIntoRows(jsonInput.value);
  });

  if (jsonInput.form) {
    jsonInput.form.addEventListener('ae:discarded', () => loadJsonIntoRows(jsonInput.value));
    // Stop saving an item whose device rules are incomplete, and show it.
    jsonInput.form.addEventListener('submit', (event) => {
      const invalid = Array.from(listEl.children).find((row) => {
        if (!row.querySelector('[data-node-rules-toggle]').checked) return false;
        if (!row._targeting && row._pendingRules) return false;
        const targeting = ensureTargeting(row);
        const valid = Boolean(targeting) && targeting.validate(true);
        if (!valid && row.querySelector('[data-node-body]').hidden) row.querySelector('[data-collapse-toggle]').click();
        return !valid;
      });
      if (invalid) {
        event.preventDefault();
        const field = invalid.querySelector('[aria-invalid="true"]') || invalid.querySelector('[data-node-rules-toggle]');
        if (field) field.focus();
        return;
      }
      syncJsonFromRows();
    });
  }

  if (!loadJsonIntoRows(jsonInput.value)) {
    appendDefaultRow();
    syncJsonFromRows();
  }
})();
