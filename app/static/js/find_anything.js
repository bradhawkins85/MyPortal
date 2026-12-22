(function () {
  'use strict';

  // "Find anything": pages come from the left menu, so people only see pages they
  // can open. Records come from /api/search/quick.

  const modal = document.querySelector('[data-find-modal]');
  if (!modal) {
    return;
  }
  const input = modal.querySelector('[data-find-input]');
  const results = modal.querySelector('[data-find-results]');
  const status = modal.querySelector('[data-find-status]');
  const WAIT_MS = 350;
  let opener = null;
  let timer = 0;
  let request = null;
  let options = [];
  let active = -1;

  function pages(query) {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const seen = new Set();
    return Array.from(document.querySelectorAll('#primary-navigation a[href^="/"]')).map((link) => ({
      title: (link.querySelector('.menu__label') || link).textContent.trim().replace(/\s+/g, ' '),
      url: link.getAttribute('href'),
      detail: '',
    })).filter((page) => {
      const name = page.title.toLowerCase();
      if (!page.title || seen.has(page.url) || !words.every((word) => name.includes(word))) {
        return false;
      }
      seen.add(page.url);
      return true;
    }).slice(0, 5);
  }

  function select(index) {
    options.forEach((option, position) => option.setAttribute('aria-selected', String(position === index)));
    active = index;
    if (options[index]) {
      input.setAttribute('aria-activedescendant', options[index].id);
      options[index].scrollIntoView({ block: 'nearest' });
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function draw(groups) {
    options = [];
    results.replaceChildren(...groups.filter((group) => group.items.length).map((group, number) => {
      const section = document.createElement('div');
      section.setAttribute('role', 'group');
      section.setAttribute('aria-labelledby', `find-group-${number}`);
      const heading = document.createElement('p');
      heading.className = 'find-box__group';
      heading.id = `find-group-${number}`;
      heading.textContent = group.label;
      section.append(heading);
      group.items.forEach((item) => {
        const link = document.createElement('a');
        link.className = 'find-box__item';
        link.id = `find-option-${options.length}`;
        link.href = item.url;
        link.tabIndex = -1;
        link.setAttribute('role', 'option');
        const title = document.createElement('span');
        title.className = 'find-box__title';
        title.textContent = item.title;
        link.append(title);
        if (item.detail) {
          const detail = document.createElement('span');
          detail.className = 'find-box__detail';
          detail.textContent = item.detail;
          link.append(detail);
        }
        options.push(link);
        section.append(link);
      });
      return section;
    }));
    input.setAttribute('aria-expanded', String(options.length > 0));
    select(options.length ? 0 : -1);
  }

  function count() {
    return options.length === 1 ? '1 result.' : `${options.length} results.`;
  }

  async function search() {
    const query = input.value.trim();
    if (request) {
      request.abort();
    }
    if (query.length < 2) {
      draw([]);
      status.textContent = 'Type at least two characters.';
      return;
    }
    const current = new AbortController();
    request = current;
    const menu = { label: 'Pages', items: pages(query) };
    draw([menu]);
    status.textContent = 'Searching…';
    try {
      const response = await fetch(`/api/search/quick?q=${encodeURIComponent(query)}`, {
        headers: { Accept: 'application/json' },
        signal: current.signal,
      });
      if (!response.ok) {
        throw new Error('search failed');
      }
      const { groups = [] } = await response.json();
      draw([menu, ...groups]);
      status.textContent = options.length ? count() : 'Nothing found. Try other words.';
    } catch (problem) {
      if (problem.name !== 'AbortError') {
        status.textContent = 'The search did not work. Try again.';
      }
    }
  }

  function open(event) {
    if (event) {
      event.preventDefault();
    }
    if (!modal.hidden) {
      return;
    }
    opener = event && event.currentTarget instanceof HTMLElement ? event.currentTarget : document.activeElement;
    modal.hidden = false;
    input.focus();
    input.select();
  }

  function close() {
    modal.hidden = true;
    if (opener && typeof opener.focus === 'function') {
      opener.focus();
    }
  }

  document.querySelectorAll('[data-find-open]').forEach((button) => {
    button.addEventListener('click', open);
    button.addEventListener('keydown', (event) => { if (event.key === ' ') { open(event); } });
  });
  modal.querySelector('[data-find-close]').addEventListener('click', close);
  modal.addEventListener('click', (event) => { if (event.target === modal) { close(); } });
  document.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === 'k' && !event.defaultPrevented) {
      // Ctrl+K inserts a link in the rich text editors.
      if (event.target instanceof HTMLElement && event.target.isContentEditable) {
        return;
      }
      event.preventDefault();
      open();
    }
  });
  modal.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      close();
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (options.length) {
        select((active + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length);
      }
    } else if (event.key === 'Enter' && event.target === input && options[active]) {
      event.preventDefault();
      options[active].click();
    } else if (event.key === 'Tab') {
      const stops = Array.from(modal.querySelectorAll('input, button, [data-find-ask]'));
      const edge = event.shiftKey ? stops[0] : stops[stops.length - 1];
      if (event.target === edge) {
        event.preventDefault();
        (event.shiftKey ? stops[stops.length - 1] : stops[0]).focus();
      }
    }
  });
  input.addEventListener('input', () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(search, WAIT_MS);
  });
})();
