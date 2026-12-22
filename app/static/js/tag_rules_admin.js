/* AI tag synonyms and AI tag exclusions: two lists with the same shape. */
(function () {
  'use strict';

  const ui = () => window.MyPortalUI;

  const PAGES = {
    synonyms: {
      root: '[data-tag-synonyms]',
      url: '/api/tag-synonyms',
      form: 'synonym-form',
      table: 'synonyms-table',
      items: (data) => data.synonyms || [],
      key: (item) => item.variant_slug,
      cells: (item) => [
        ['Replace this tag', item.variant_slug],
        ['With this tag', item.canonical_slug],
      ],
      confirm: (key) => `Stop replacing "${key}"? Tags that were already changed stay as they are.`,
      body: (form) => ({
        variant: form.elements.variant.value.trim(),
        canonical: form.elements.canonical.value.trim(),
        apply_to_existing: form.elements.apply_to_existing.checked,
      }),
      added: (result) =>
        `"${result.variant_slug}" now becomes "${result.canonical_slug}". ` +
        `Changed ${count(result.tickets_updated, 'ticket')} and ${count(result.articles_updated, 'article')}.`,
      loaded: renderPreferred,
      failed: 'The synonyms could not be loaded. Refresh the page to try again.',
    },
    exclusions: {
      root: '[data-tag-exclusions]',
      url: '/api/tag-exclusions',
      form: 'exclusion-form',
      table: 'exclusions-table',
      items: (data) => data.exclusions || [],
      key: (item) => item.tag_slug,
      cells: (item) => [['Tag', item.tag_slug]],
      confirm: (key) => `Let AI use the tag "${key}" again?`,
      body: (form) => ({ tag_slug: form.elements.tag_slug.value.trim() }),
      added: () => 'Exclusion added.',
      failed: 'The exclusions could not be loaded. Refresh the page to try again.',
    },
  };

  function count(number, noun) {
    const total = Number(number) || 0;
    return `${total} ${noun}${total === 1 ? '' : 's'}`;
  }

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  async function request(url, options, fallback) {
    const response = await fetch(url, {
      credentials: 'same-origin',
      ...options,
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(typeof data.detail === 'string' ? data.detail : fallback);
    }
    return data;
  }

  function renderPreferred(data) {
    const tags = data.preferred_tags || [];
    const list = document.getElementById('preferred-tags');
    const options = document.getElementById('preferred-tag-options');
    options.replaceChildren(
      ...tags.map((tag) => {
        const option = document.createElement('option');
        option.value = tag;
        return option;
      }),
    );
    if (!tags.length) {
      const empty = document.createElement('span');
      empty.className = 'text-muted';
      empty.textContent = 'No tag is used on more than one ticket or article yet.';
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(
      ...tags.map((tag) => {
        const chip = document.createElement('span');
        chip.className = 'tag tag--muted';
        chip.textContent = tag;
        return chip;
      }),
    );
  }

  function buildRow(page, item) {
    const row = document.createElement('tr');
    page.cells(item).forEach(([label, value]) => {
      const cell = document.createElement('td');
      cell.dataset.label = label;
      cell.textContent = value;
      row.append(cell);
    });
    const added = document.createElement('td');
    added.dataset.label = 'Added';
    added.dataset.value = item.created_at || '';
    added.textContent = item.created_at ? window.MyPortalTime?.format(item.created_at) || item.created_at : '—';
    const actions = document.createElement('td');
    actions.className = 'table__actions';
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'button button--ghost button--small';
    remove.dataset.tagRuleDelete = page.key(item);
    remove.textContent = 'Remove';
    const context = document.createElement('span');
    context.className = 'visually-hidden';
    context.textContent = ` ${page.key(item)}`;
    remove.append(context);
    actions.append(remove);
    row.append(added, actions);
    return row;
  }

  function setup(page) {
    const root = document.querySelector(page.root);
    if (!root) {
      return;
    }
    const table = document.getElementById(page.table);
    const wrapper = root.querySelector('[data-tag-rules-table]');
    const empty = root.querySelector('[data-tag-rules-empty]');
    const status = root.querySelector('[data-tag-rules-status]');
    const form = document.getElementById(page.form);
    const error = form.querySelector('[data-tag-rules-error]');

    async function load() {
      try {
        const data = await request(page.url, {}, page.failed);
        const items = page.items(data);
        table.tBodies[0].replaceChildren(...items.map((item) => buildRow(page, item)));
        wrapper.hidden = !items.length;
        empty.hidden = Boolean(items.length);
        status.hidden = true;
        page.loaded?.(data);
        table.dispatchEvent(new CustomEvent('table:rows-updated'));
      } catch (problem) {
        status.hidden = false;
        status.textContent = page.failed;
      }
    }

    table.addEventListener('click', async (event) => {
      const button = event.target instanceof Element ? event.target.closest('[data-tag-rule-delete]') : null;
      if (!button || !window.confirm(page.confirm(button.dataset.tagRuleDelete))) {
        return;
      }
      button.disabled = true;
      try {
        await request(
          `${page.url}/${encodeURIComponent(button.dataset.tagRuleDelete)}`,
          { method: 'DELETE' },
          'It could not be removed. Try again.',
        );
        await load();
      } catch (problem) {
        ui().notify(problem.message);
        button.disabled = false;
      }
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      error.hidden = true;
      const missing = Array.from(form.querySelectorAll('[required]')).find((field) => !field.value.trim());
      if (missing) {
        error.textContent = 'Fill in every box to continue.';
        error.hidden = false;
        missing.focus();
        return;
      }
      try {
        const result = await request(
          page.url,
          { method: 'POST', body: JSON.stringify(page.body(form)) },
          'It could not be saved. Try again.',
        );
        ui().closeModal(form.closest('.modal'));
        ui().notify(page.added(result), 'success');
        await load();
      } catch (problem) {
        error.textContent = problem.message;
        error.hidden = false;
      }
    });

    load();
  }

  Object.values(PAGES).forEach(setup);
})();
