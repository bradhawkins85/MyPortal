/*
 * Microsoft 365 apps (/m365/apps) and the app alert list
 * (/m365/apps/alert-list): a refresh once a check finishes, search, and a
 * preview of what an alert list entry finds. The pages work without it.
 */
(function () {
  'use strict';

  function startPolling(page, progress) {
    const started = Date.parse(page.dataset.mappChecking);
    const giveUpAt = Date.now() + 5 * 60 * 1000;
    progress.textContent = 'Reading this tenant\'s apps. This page refreshes when it finishes.';
    const poll = async () => {
      try {
        const response = await fetch('/api/m365/apps?q=none', { headers: { Accept: 'application/json' } });
        if (response.ok) {
          const checkedAt = (await response.json()).checked_at;
          if (checkedAt && Date.parse(checkedAt) >= started) {
            window.location.replace('/m365/apps');
            return;
          }
        }
      } catch (error) {
        // Try again on the next pass.
      }
      if (Date.now() < giveUpAt) {
        window.setTimeout(poll, 3000);
      } else {
        progress.textContent = 'The check is taking longer than usual. Reload the page later to see the results.';
      }
    };
    poll();
  }

  const page = document.querySelector('[data-mapp-checking]');
  const progress = document.querySelector('[data-mapp-progress]');
  if (page && progress) startPolling(page, progress);

  const search = document.querySelector('[data-mapp-search]');
  if (search) {
    const items = Array.from(document.querySelectorAll('[data-mapp-item]'));
    const noResults = document.querySelector('[data-mapp-no-results]');
    search.addEventListener('input', () => {
      const query = search.value.trim().toLowerCase();
      items.forEach((item) => {
        item.hidden = !item.querySelector('.mapp-entry__body').textContent.toLowerCase().includes(query);
      });
      if (noResults) noResults.hidden = items.some((item) => !item.hidden);
    });
  }

  function startPreview(form) {
    const status = form.querySelector('[data-mapp-preview-status]');
    const list = form.querySelector('[data-mapp-preview-list]');
    const error = form.querySelector('[data-mapp-error]');
    const prompt = status.textContent;
    const MAX_SHOWN = 50;
    let timer = 0;
    let latest = 0;

    function show(text, items) {
      status.textContent = text;
      list.replaceChildren(...items.slice(0, MAX_SHOWN).map((app) => {
        const row = document.createElement('li');
        const company = document.createElement('strong');
        company.textContent = app.company;
        row.append(company, ` ${app.name}${app.active ? '' : ` (${app.status})`}`);
        return row;
      }));
    }

    async function preview() {
      const current = ++latest;
      const value = form.elements.match_value.value.trim();
      if (!value) {
        show(prompt, []);
        return;
      }
      const query = new URLSearchParams({ match_type: form.elements.match_type.value, match_value: value });
      try {
        const response = await fetch(`/api/m365/apps/alert-list/preview?${query}`, { headers: { Accept: 'application/json' } });
        const body = await response.json();
        if (current !== latest) return;
        if (!response.ok) {
          show(typeof body.detail === 'string' ? body.detail : prompt, []);
        } else if (!body.items.length) {
          show('No company has this app. You are told if one adds it.', []);
        } else {
          const found = `Found at ${body.companies} ${body.companies === 1 ? 'company' : 'companies'}.`;
          show(body.items.length > MAX_SHOWN ? `${found} The first ${MAX_SHOWN} apps are shown.` : found, body.items);
        }
      } catch (failure) {
        if (current === latest) show('Couldn\'t look for the app. You can still save.', []);
      }
    }

    form.addEventListener('input', (event) => {
      if (event.target.name === 'reason') return;
      window.clearTimeout(timer);
      timer = window.setTimeout(preview, 300);
    });
    form.closest('.modal').addEventListener('ui:modal-open', (event) => {
      // An error is about what was sent, not about the entry opened next.
      if (error && event.detail && event.detail.trigger) error.hidden = true;
      preview();
    });
    if (form.elements.match_value.value) preview();
  }

  const form = document.querySelector('[data-mapp-entry-form]');
  if (form) startPreview(form);
})();
