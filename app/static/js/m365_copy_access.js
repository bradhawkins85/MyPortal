(function () {
  'use strict';

  var STATUS_LABELS = {
    added: 'Added',
    already: 'Already had it',
    skipped: 'Skipped',
    failed: 'Failed'
  };
  var STATUS_VARIANTS = {
    added: 'success',
    already: 'neutral',
    skipped: 'warning',
    failed: 'danger'
  };

  function readConfig() {
    var node = document.querySelector('[data-copy-access-config]');
    if (!node) return null;
    try {
      return JSON.parse(node.getAttribute('data-copy-access-config') || '{}');
    } catch (error) {
      return null;
    }
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function chip(text, variant) {
    return el('span', 'mca-chip' + (variant ? ' mca-chip--' + variant : ''), text);
  }

  function init() {
    var modal = document.getElementById('copy-access-modal');
    var config = readConfig();
    if (!modal || !config) return;

    var form = modal.querySelector('[data-mca-form]');
    var titleEl = modal.querySelector('[data-mca-title]');
    var subtitleEl = modal.querySelector('[data-mca-subtitle]');
    var loadingEl = modal.querySelector('[data-mca-loading]');
    var errorEl = modal.querySelector('[data-mca-error]');
    var contentEl = modal.querySelector('[data-mca-content]');
    var groupsEl = modal.querySelector('[data-mca-groups]');
    var mailboxesEl = modal.querySelector('[data-mca-mailboxes]');
    var groupCountEl = modal.querySelector('[data-mca-group-count]');
    var mailboxCountEl = modal.querySelector('[data-mca-mailbox-count]');
    var searchEl = modal.querySelector('[data-mca-search]');
    var noResultsEl = modal.querySelector('[data-mca-no-results]');
    var selectAllBtn = modal.querySelector('[data-mca-select-all]');
    var targetEl = modal.querySelector('[data-mca-target]');
    var summaryEl = modal.querySelector('[data-mca-summary]');
    var resultsEl = modal.querySelector('[data-mca-results]');
    var submitBtn = modal.querySelector('[data-mca-submit]');
    var canCopy = Boolean(config.canCopy && submitBtn);
    var users = Array.isArray(config.users) ? config.users : [];

    var sourceUpn = '';
    var sourceName = '';
    var trigger = null;
    var busy = false;
    var dirty = false;
    var requestId = 0;

    function checkboxes() {
      return Array.prototype.slice.call(modal.querySelectorAll('input[data-mca-item]:not(:disabled)'));
    }

    function checked() {
      return checkboxes().filter(function (input) { return input.checked; });
    }

    function targetName() {
      if (!targetEl || !targetEl.value) return '';
      var option = targetEl.options[targetEl.selectedIndex];
      return option ? option.textContent : targetEl.value;
    }

    function updateSummary() {
      if (!canCopy) return;
      var selected = checked();
      var groups = selected.filter(function (i) { return i.dataset.mcaItem === 'group'; }).length;
      var mailboxes = selected.length - groups;
      var parts = [];
      if (groups) parts.push(groups + ' group' + (groups === 1 ? '' : 's'));
      if (mailboxes) parts.push(mailboxes + ' mailbox' + (mailboxes === 1 ? '' : 'es'));
      if (!selected.length) {
        summaryEl.textContent = 'Tick the groups and mailboxes to copy, then choose who should get them.';
      } else if (!targetEl.value) {
        summaryEl.textContent = parts.join(' and ') + ' selected. Choose who should get them.';
      } else {
        summaryEl.textContent = targetName() + ' will be added to ' + parts.join(' and ') + '.';
      }
      submitBtn.disabled = busy || !selected.length || !targetEl.value;
      if (selectAllBtn) {
        var all = checkboxes();
        var allChecked = all.length > 0 && selected.length === all.length;
        selectAllBtn.textContent = allChecked ? 'Clear selection' : 'Select all';
        selectAllBtn.setAttribute('aria-pressed', allChecked ? 'true' : 'false');
        selectAllBtn.disabled = !all.length;
      }
    }

    function renderItem(kind, value, title, detail, chips, blockedReason) {
      var row = el('label', 'mca-item' + (blockedReason ? ' is-blocked' : ''));
      var box = document.createElement('input');
      box.type = 'checkbox';
      box.value = value;
      box.dataset.mcaItem = kind;
      if (!canCopy || blockedReason) {
        box.disabled = true;
        if (!canCopy) box.hidden = true;
      }
      row.appendChild(box);
      var text = el('span', 'mca-item__text');
      text.appendChild(el('span', 'mca-item__title', title));
      if (detail) text.appendChild(el('span', 'mca-item__detail', detail));
      if (blockedReason) text.appendChild(el('span', 'mca-item__note', blockedReason));
      row.appendChild(text);
      var chipWrap = el('span', 'mca-item__chips');
      chips.forEach(function (c) { chipWrap.appendChild(c); });
      row.appendChild(chipWrap);
      row.dataset.mcaSearch = [title, detail].join(' ').toLowerCase();
      return row;
    }

    function renderList(container, items, emptyText, build) {
      container.innerHTML = '';
      if (!items.length) {
        container.appendChild(el('p', 'mca-empty', emptyText));
        return;
      }
      var list = el('div', 'mca-list');
      items.forEach(function (item) { list.appendChild(build(item)); });
      container.appendChild(list);
    }

    function render(profile) {
      var groups = Array.isArray(profile.groups) ? profile.groups : [];
      var mailboxes = Array.isArray(profile.mailboxes) ? profile.mailboxes : [];
      groupCountEl.textContent = String(groups.length);
      mailboxCountEl.textContent = String(mailboxes.length);
      renderList(groupsEl, groups, 'This user is not a member of any groups.', function (group) {
        return renderItem('group', group.id, group.display_name, group.mail || '', [chip(group.kind)], group.copyable ? '' : group.blocked_reason);
      });
      renderList(mailboxesEl, mailboxes, 'No shared mailbox access found. Run a mailbox sync if you expect some.', function (mailbox) {
        return renderItem('mailbox', mailbox.email, mailbox.display_name, mailbox.email, [chip('Full access')], '');
      });
      applySearch();
      updateSummary();
    }

    function applySearch() {
      var term = (searchEl.value || '').trim().toLowerCase();
      var visible = 0;
      modal.querySelectorAll('.mca-item').forEach(function (row) {
        var match = !term || row.dataset.mcaSearch.indexOf(term) !== -1;
        row.hidden = !match;
        if (match) visible += 1;
      });
      noResultsEl.hidden = !term || visible > 0;
    }

    function populateTargets() {
      if (!targetEl) return;
      targetEl.innerHTML = '';
      targetEl.appendChild(new Option('Choose a user…', ''));
      users
        .filter(function (u) { return String(u.upn || '').toLowerCase() !== sourceUpn.toLowerCase(); })
        .sort(function (a, b) { return String(a.name).localeCompare(String(b.name)); })
        .forEach(function (u) {
          targetEl.appendChild(new Option(u.name === u.upn ? u.upn : u.name + ' (' + u.upn + ')', u.upn));
        });
    }

    function showResults(result) {
      resultsEl.innerHTML = '';
      var items = (result.groups || []).concat(result.mailboxes || []);
      items.forEach(function (item) {
        var li = el('li', 'mca-results__item');
        li.appendChild(el('span', 'status status--' + (STATUS_VARIANTS[item.status] || 'neutral'), STATUS_LABELS[item.status] || item.status));
        var text = el('span', 'mca-results__text', item.display_name);
        if (item.message) text.appendChild(el('small', 'mca-item__note', item.message));
        li.appendChild(text);
        resultsEl.appendChild(li);
      });
      resultsEl.hidden = !items.length;
      var s = result.summary || {};
      var parts = [];
      if (s.added) parts.push(s.added + ' added');
      if (s.already) parts.push(s.already + ' already in place');
      if (s.skipped) parts.push(s.skipped + ' skipped');
      if (s.failed) parts.push(s.failed + ' failed');
      summaryEl.textContent = 'Done for ' + targetName() + ': ' + (parts.join(', ') || 'nothing to change') + '.';
    }

    function load() {
      var id = ++requestId;
      loadingEl.hidden = false;
      errorEl.hidden = true;
      contentEl.hidden = true;
      fetch('/m365/mailboxes/access-profile?upn=' + encodeURIComponent(sourceUpn), { headers: { Accept: 'application/json' } })
        .then(function (resp) { return resp.json().then(function (data) { return { ok: resp.ok, data: data }; }); })
        .then(function (res) {
          if (id !== requestId) return;
          loadingEl.hidden = true;
          if (!res.ok || res.data.error) {
            errorEl.textContent = res.data.error || res.data.detail || 'Failed to load groups and access.';
            errorEl.hidden = false;
            return;
          }
          render(res.data);
          contentEl.hidden = false;
        })
        .catch(function () {
          if (id !== requestId) return;
          loadingEl.hidden = true;
          errorEl.textContent = 'Failed to load groups and access. Please try again.';
          errorEl.hidden = false;
        });
    }

    function onKeydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
      }
    }

    function open(button) {
      trigger = button;
      sourceUpn = button.getAttribute('data-upn') || '';
      sourceName = button.getAttribute('data-display-name') || sourceUpn;
      titleEl.textContent = sourceName;
      subtitleEl.textContent = sourceUpn;
      searchEl.value = '';
      groupsEl.innerHTML = '';
      mailboxesEl.innerHTML = '';
      dirty = false;
      busy = false;
      if (resultsEl) { resultsEl.hidden = true; resultsEl.innerHTML = ''; }
      populateTargets();
      updateSummary();
      modal.hidden = false;
      modal.classList.add('is-visible');
      modal.setAttribute('aria-hidden', 'false');
      document.body.classList.add('mca-modal-open');
      document.addEventListener('keydown', onKeydown);
      var closeBtn = modal.querySelector('[data-mca-close]');
      if (closeBtn) closeBtn.focus();
      load();
    }

    function close() {
      if (busy) return;
      if (dirty && checked().length && !window.confirm('Close without copying the selected access?')) return;
      requestId += 1;
      modal.hidden = true;
      modal.classList.remove('is-visible');
      modal.setAttribute('aria-hidden', 'true');
      document.body.classList.remove('mca-modal-open');
      document.removeEventListener('keydown', onKeydown);
      if (trigger && typeof trigger.focus === 'function') trigger.focus();
      trigger = null;
    }

    document.querySelectorAll('[data-copy-access-btn]').forEach(function (button) {
      button.addEventListener('click', function () {
        var menu = button.closest('details');
        if (menu) menu.open = false;
        open(button);
      });
    });
    modal.querySelectorAll('[data-mca-close]').forEach(function (btn) { btn.addEventListener('click', close); });
    modal.addEventListener('click', function (event) { if (event.target === modal) close(); });
    searchEl.addEventListener('input', applySearch);
    modal.addEventListener('change', function (event) {
      if (event.target && (event.target.matches('input[data-mca-item]') || event.target === targetEl)) {
        dirty = true;
        updateSummary();
      }
    });

    if (selectAllBtn) {
      selectAllBtn.addEventListener('click', function () {
        var all = checkboxes();
        var select = checked().length !== all.length;
        all.forEach(function (input) { input.checked = select; });
        dirty = true;
        updateSummary();
      });
    }

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      if (!canCopy || busy) return;
      var selected = checked();
      if (!selected.length || !targetEl.value) { updateSummary(); return; }
      var payload = {
        source_upn: sourceUpn,
        target_upn: targetEl.value,
        group_ids: selected.filter(function (i) { return i.dataset.mcaItem === 'group'; }).map(function (i) { return i.value; }),
        mailbox_emails: selected.filter(function (i) { return i.dataset.mcaItem === 'mailbox'; }).map(function (i) { return i.value; })
      };
      if (!window.confirm('Add ' + targetName() + ' to ' + selected.length + ' selected item' + (selected.length === 1 ? '' : 's') + ' from ' + sourceName + '?')) return;
      busy = true;
      submitBtn.disabled = true;
      submitBtn.textContent = 'Copying…';
      summaryEl.textContent = 'Copying access to ' + targetName() + '…';
      var headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
      if (config.csrfToken) headers['X-CSRF-Token'] = config.csrfToken;
      fetch('/m365/mailboxes/copy-access', { method: 'POST', headers: headers, body: JSON.stringify(payload) })
        .then(function (resp) { return resp.json().then(function (data) { return { ok: resp.ok, data: data }; }); })
        .then(function (res) {
          busy = false;
          submitBtn.textContent = 'Copy access';
          if (!res.ok || res.data.error) {
            summaryEl.textContent = res.data.error || res.data.detail || 'Failed to copy access.';
            updateSubmitOnly();
            return;
          }
          dirty = false;
          checkboxes().forEach(function (input) { input.checked = false; });
          showResults(res.data);
          updateSubmitOnly();
        })
        .catch(function () {
          busy = false;
          submitBtn.textContent = 'Copy access';
          summaryEl.textContent = 'Failed to copy access. Please try again.';
          updateSubmitOnly();
        });
    });

    function updateSubmitOnly() {
      submitBtn.disabled = busy || !checked().length || !targetEl.value;
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
