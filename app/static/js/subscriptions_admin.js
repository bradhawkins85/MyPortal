(function () {
  'use strict';

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
  }

  async function send(id, method, body) {
    const response = await fetch(`/api/v1/subscriptions/${encodeURIComponent(id)}`, {
      method,
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRF-Token': csrfToken() },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(typeof payload.detail === 'string' ? payload.detail : 'The subscription could not be changed. Try again.');
    }
  }

  function reload(message) {
    window.MyPortalUI.notify(message, 'success', { afterReload: true });
    window.location.reload();
  }

  const form = document.querySelector('[data-subscription-edit-form]');
  form?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const error = form.querySelector('[data-subscription-error]');
    const save = form.querySelector('[type="submit"]');
    error.hidden = true;
    save.disabled = true;
    try {
      await send(form.elements.id.value, 'PATCH', {
        status: form.elements.status.value,
        autoRenew: form.elements.autoRenew.checked,
      });
      reload('Subscription updated.');
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
      save.disabled = false;
    }
  });

  document.addEventListener('click', async (event) => {
    const button = event.target instanceof Element ? event.target.closest('[data-subscription-delete]') : null;
    if (!button) {
      return;
    }
    const name = button.dataset.subscriptionName;
    if (!window.confirm(`Delete ${name}? This can't be undone.`)) {
      return;
    }
    button.disabled = true;
    try {
      await send(button.dataset.subscriptionDelete, 'DELETE');
      reload(`${name} was deleted.`);
    } catch (problem) {
      window.MyPortalUI.notify(problem.message);
      button.disabled = false;
    }
  });
})();
