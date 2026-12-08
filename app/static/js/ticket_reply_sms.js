(function () {
  'use strict';

  function init() {
    const form = document.querySelector('#ticket-reply-form');
    if (!(form instanceof HTMLFormElement)) return;
    const wrapper = form.querySelector('[data-reply-sms]');
    const toggle = form.querySelector('[data-reply-sms-toggle]');
    const skipped = form.querySelector('[data-reply-sms-skipped]');
    const channel = document.querySelector('[data-reply-channel]');
    const internal = form.querySelector('input[name="isInternal"]');
    const files = form.querySelector('#ticket-reply-attachments');
    if (!(toggle instanceof HTMLInputElement)) return;

    let checkedBeforeInternal = toggle.checked;
    const imageTypes = String(
      (wrapper instanceof HTMLElement && wrapper.dataset.replySmsImageTypes) || '',
    )
      .toLowerCase()
      .split(/\s+/)
      .filter(Boolean);
    const extensionTypes = { heic: 'image/heic', heif: 'image/heif' };
    const goesBySms = (file) => {
      let type = String(file.type || '').toLowerCase();
      if (!type) {
        const extension = String(file.name || '').split('.').pop().toLowerCase();
        type = extensionTypes[extension] || '';
      }
      return imageTypes.includes(type);
    };

    const updateSkipped = () => {
      if (!(skipped instanceof HTMLElement)) return;
      const names = [];
      if (toggle.checked && !toggle.disabled && files instanceof HTMLInputElement && files.files) {
        Array.from(files.files).forEach((file) => {
          if (!goesBySms(file)) names.push(file.name);
        });
      }
      skipped.textContent = names.length
        ? `Won't go by SMS (stays on the ticket): ${names.join(', ')}`
        : '';
      skipped.hidden = names.length === 0;
    };

    const updateChannel = () => {
      if (!(channel instanceof HTMLElement)) return;
      channel.textContent = toggle.checked && !toggle.disabled ? 'Email and SMS' : 'Email';
    };

    const applyInternal = () => {
      const isInternal = internal instanceof HTMLInputElement && internal.checked;
      if (isInternal && !toggle.disabled) {
        checkedBeforeInternal = toggle.checked;
        toggle.checked = false;
        toggle.disabled = true;
      } else if (!isInternal && toggle.disabled) {
        toggle.disabled = false;
        toggle.checked = checkedBeforeInternal;
      }
      if (wrapper instanceof HTMLElement) wrapper.hidden = isInternal;
      updateChannel();
      updateSkipped();
    };

    toggle.addEventListener('change', () => {
      checkedBeforeInternal = toggle.checked;
      updateChannel();
      updateSkipped();
    });
    if (files instanceof HTMLInputElement) files.addEventListener('change', updateSkipped);
    if (internal instanceof HTMLInputElement) internal.addEventListener('change', applyInternal);
    applyInternal();
  }

  const POLL_MS = 10000;
  const POLL_LIMIT_MS = 10 * 60 * 1000;
  const VARIANTS = ['info', 'neutral', 'success', 'danger'];
  let pollTimer = null;
  let pollStarted = 0;

  function toast(message, variant) {
    if (window.__portalToast && message) window.__portalToast.show(message, { variant });
  }

  function statusUrl() {
    const timeline = document.querySelector('[data-reply-sms-status-url]');
    return timeline instanceof HTMLElement ? timeline.dataset.replySmsStatusUrl || '' : '';
  }

  function pillFor(replyId) {
    return document.querySelector(`[data-reply-sms-status][data-reply-id="${replyId}"]`);
  }

  function setPill(pill, state, label, variant, title) {
    pill.dataset.state = state;
    pill.textContent = label;
    VARIANTS.forEach((name) => pill.classList.remove(`status--${name}`));
    pill.classList.add(`status--${variant}`);
    if (title !== undefined) pill.title = title;
  }

  function removeNotice(replyId) {
    document
      .querySelectorAll(`[data-reply-sms-error][data-reply-id="${replyId}"]`)
      .forEach((node) => node.remove());
  }

  function buildNotice(pill, item) {
    const body = pill.closest('.timeline__event')?.querySelector('.timeline__body');
    const ticketId = document.querySelector('[data-ticket-timeline]')?.dataset.ticketId;
    const csrf = document.querySelector('input[name="_csrf"]');
    if (!(body instanceof HTMLElement)) return;
    const notice = document.createElement('div');
    notice.className = 'timeline__sms-error';
    notice.setAttribute('role', 'status');
    notice.setAttribute('aria-live', 'polite');
    notice.dataset.replySmsError = '';
    notice.dataset.replyId = String(item.reply_id);
    const text = document.createElement('span');
    text.dataset.replySmsErrorText = '';
    text.textContent = item.error || 'The SMS could not be sent.';
    notice.appendChild(text);
    if (item.can_retry && ticketId && csrf instanceof HTMLInputElement) {
      const form = document.createElement('form');
      form.method = 'post';
      form.action = `/admin/tickets/${ticketId}/replies/${item.reply_id}/sms/retry`;
      form.dataset.replySmsRetry = '';
      const token = document.createElement('input');
      token.type = 'hidden';
      token.name = '_csrf';
      token.value = csrf.value;
      const button = document.createElement('button');
      button.type = 'submit';
      button.className = 'button button--small button--secondary';
      button.textContent = 'Retry';
      form.append(token, button);
      bindRetry(form);
      notice.appendChild(form);
    }
    body.prepend(notice);
  }

  function applyItem(item) {
    const pill = pillFor(item.reply_id);
    if (!pill) return;
    const lines = (item.recipients || []).map(
      (r) => `${r.phone_number}: ${r.state}${r.error ? ` (${r.error})` : ''}`,
    );
    setPill(pill, item.state, item.label, item.variant, lines.join('\n'));
    const existing = document.querySelector(
      `[data-reply-sms-error][data-reply-id="${item.reply_id}"]`,
    );
    if (item.state !== 'failed') {
      removeNotice(item.reply_id);
    } else if (existing) {
      const text = existing.querySelector('[data-reply-sms-error-text]');
      if (text) text.textContent = item.error || 'The SMS could not be sent.';
    } else {
      buildNotice(pill, item);
    }
  }

  function pending() {
    return Array.from(document.querySelectorAll('[data-reply-sms-status]')).some(
      (pill) => pill.dataset.state === 'sending' || pill.dataset.state === 'sent',
    );
  }

  async function poll() {
    const url = statusUrl();
    if (!url || document.hidden) return;
    try {
      const response = await fetch(url, {
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
      });
      if (!response.ok) return;
      const payload = await response.json();
      (payload.replies || []).forEach(applyItem);
    } catch (error) {
      /* try again on the next tick */
    }
  }

  function stopPolling() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling() {
    if (pollTimer !== null || !statusUrl() || !pending()) return;
    pollStarted = Date.now();
    pollTimer = window.setInterval(async () => {
      if (Date.now() - pollStarted > POLL_LIMIT_MS) {
        stopPolling();
        return;
      }
      await poll();
      if (!pending()) stopPolling();
    }, POLL_MS);
  }

  function bindRetry(form) {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (button instanceof HTMLButtonElement) button.disabled = true;
      const notice = form.closest('[data-reply-sms-error]');
      const replyId = notice instanceof HTMLElement ? notice.dataset.replyId : '';
      try {
        const response = await fetch(form.action, {
          method: 'POST',
          body: new FormData(form),
          headers: { Accept: 'application/json' },
          credentials: 'same-origin',
        });
        const payload = await response.json().catch(() => ({}));
        const result = payload.status;
        const pill = replyId ? pillFor(replyId) : null;
        if (response.ok && result === 'queued') {
          if (pill) setPill(pill, 'sending', 'SMS sending', 'info');
          if (replyId) removeNotice(replyId);
          startPolling();
          toast(payload.message || 'Sending the SMS again.', 'success');
          return;
        }
        if (response.ok && (result === 'busy' || result === 'nothing_to_retry')) {
          toast(payload.message, 'info');
          await poll();
          startPolling();
          return;
        }
        toast(payload.message || payload.detail || 'The SMS could not be retried.', 'error');
        if (response.ok) await poll();
      } catch (error) {
        toast('The SMS could not be retried. Check your connection and try again.', 'error');
      } finally {
        if (button instanceof HTMLButtonElement && button.isConnected) button.disabled = false;
      }
    });
  }

  function initStatus() {
    document.querySelectorAll('form[data-reply-sms-retry]').forEach(bindRetry);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && pollTimer !== null) poll();
    });
    startPolling();
  }

  function boot() {
    init();
    initStatus();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
