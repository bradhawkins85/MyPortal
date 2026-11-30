// Service catalog editor (/admin/service-catalog). Shows the options box only
// for choice questions, hides spare blank question rows behind "+ Add a
// question", and previews the questions customers will see. Without
// JavaScript every row shows and the form still saves.
(function () {
  'use strict';

  const form = document.querySelector('[data-sc-form]');
  if (!form) return;
  const modal = form.closest('[data-sc-modal]');
  const add = form.querySelector('[data-sc-add]');
  const preview = form.querySelector('[data-sc-preview]');
  const title = form.querySelector('[data-sc-preview-title]');
  const name = form.querySelector('[data-sc-name]');

  const rows = Array.from(form.querySelectorAll('[data-sc-row]'));
  rows.forEach((row) => { if (row.hasAttribute('data-sc-blank')) row.hidden = true; });

  function sync() {
    rows.forEach((row) => {
      const type = row.querySelector('[data-sc-type]');
      const options = row.querySelector('[data-sc-options]');
      if (type && options) options.hidden = type.value !== 'select';
    });
    if (title) title.textContent = (name && name.value.trim()) || 'Your request';
    const labels = rows.map((row) => {
      const label = row.querySelector('input[name$="_label"]');
      const required = row.querySelector('input[name$="_required"]');
      return label && label.value.trim() ? label.value.trim() + (required && required.checked ? '' : ' (optional)') : '';
    }).filter(Boolean);
    preview.replaceChildren(...(labels.length ? labels : ['Add a question to see it here.']).map((text) => {
      const item = document.createElement('li');
      item.textContent = text;
      return item;
    }));
    if (add) add.hidden = !rows.some((row) => row.hidden);
  }

  if (add) {
    add.addEventListener('click', () => {
      const next = rows.find((row) => row.hidden);
      if (next) {
        next.hidden = false;
        const input = next.querySelector('input');
        if (input) input.focus();
      }
      sync();
    });
  }
  form.addEventListener('input', sync);
  form.addEventListener('change', sync);
  if (modal) {
    modal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') window.location.assign('/admin/service-catalog');
    });
    if (name) name.focus();
  }
  sync();
})();
