(function () {
  'use strict';

  // "Draft a script with AI" on rmm/scripts.html. The draft only exists in this window.

  const modal = document.querySelector('[data-rmm-draft-modal]');
  const openers = document.querySelectorAll('[data-rmm-draft-open]');
  if (!modal || !openers.length) {
    return;
  }
  const find = (name) => modal.querySelector(`[data-rmm-draft-${name}]`);
  const form = find('form');
  const request = find('request');
  const error = find('error');
  const status = find('status');
  const result = find('result');
  const copy = find('copy');
  const submit = find('submit');
  let opener = null;

  function close() {
    modal.hidden = true;
    document.body.classList.remove('modal-open');
    if (opener) {
      opener.focus();
    }
  }

  function open(event) {
    opener = event.currentTarget;
    modal.hidden = false;
    document.body.classList.add('modal-open');
    request.focus();
  }

  function fill(name, items, build) {
    const list = find(`${name}-list`);
    list.replaceChildren(...items.map((item) => {
      const row = document.createElement('li');
      build(row, item);
      return row;
    }));
    find(name).hidden = !items.length;
  }

  function show(draft) {
    find('name').textContent = draft.name;
    find('description').textContent = draft.description;
    find('content').value = draft.content;
    fill('review', draft.review || [], (row, item) => {
      row.className = 'rmm-review__item';
      const chip = document.createElement('span');
      chip.className = `status status--${item.level === 'high' ? 'danger' : 'warning'}`;
      chip.textContent = `Line ${item.line}`;
      row.append(chip, ` ${item.text}`);
    });
    fill('notes', draft.notes || [], (row, item) => { row.textContent = item; });
    result.hidden = false;
    copy.hidden = false;
    submit.textContent = 'Write it again';
  }

  async function write(event) {
    event.preventDefault();
    error.hidden = true;
    if (request.value.trim().length < 10) {
      error.textContent = 'Say what the script should do.';
      error.hidden = false;
      request.focus();
      return;
    }
    submit.disabled = true;
    result.hidden = true;
    copy.hidden = true;
    status.textContent = 'Writing the script. This can take a minute.';
    try {
      const token = document.querySelector('meta[name="csrf-token"]');
      const response = await fetch('/api/rmm/scripts/draft', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': token ? token.content : '' },
        body: JSON.stringify({ request: request.value.trim(), language: find('language').value }),
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : 'The script could not be written. Try again.');
      }
      show(data);
      status.textContent = 'Read the script before you use it.';
    } catch (problem) {
      status.textContent = '';
      error.textContent = problem.message || 'The script could not be written. Try again.';
      error.hidden = false;
    } finally {
      submit.disabled = false;
    }
  }

  async function copyScript() {
    const content = find('content');
    try {
      await navigator.clipboard.writeText(content.value);
      status.textContent = 'Script copied.';
    } catch (problem) {
      content.focus();
      content.select();
      status.textContent = 'Press Ctrl+C or Cmd+C to copy the script.';
    }
  }

  openers.forEach((button) => button.addEventListener('click', open));
  modal.querySelectorAll('[data-rmm-draft-close]').forEach((button) => button.addEventListener('click', close));
  modal.addEventListener('click', (event) => { if (event.target === modal) { close(); } });
  modal.addEventListener('keydown', (event) => { if (event.key === 'Escape') { close(); } });
  form.addEventListener('submit', write);
  copy.addEventListener('click', copyScript);
})();
