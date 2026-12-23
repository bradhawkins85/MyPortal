/*
 * Confirms who is at the keyboard before a risky action, such as running a
 * command on a device. The server decides when it is needed.
 *
 * Requests made by scripts need nothing: a refused fetch() opens the dialog and
 * is sent again once the person confirms. Forms opt in:
 *   data-confirm-identity              always checks before sending
 *   data-confirm-identity="asset_ids"  only when more than one of the
 *                                      checkboxes with that name is ticked
 */
(function () {
  'use strict';

  const modal = document.querySelector('[data-confirm-identity-modal]');
  if (!modal || typeof window.fetch !== 'function') {
    return;
  }
  const HEADER = 'X-MyPortal-Confirmation-Required';
  const send = window.fetch.bind(window);
  const errorBox = modal.querySelector('[data-confirm-identity-error]');
  const passkeyPanel = modal.querySelector('[data-confirm-identity-passkey]');
  const passkeyButton = modal.querySelector('[data-confirm-identity-use-passkey]');
  const codeForm = modal.querySelector('[data-confirm-identity-code]');
  const passkeys = window.MyPortalPasskeyUtils;
  let pending = null;
  let settle = null;

  function showError(message) {
    errorBox.textContent = message || '';
    errorBox.hidden = !message;
  }

  async function call(url, body) {
    const response = await send(url, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await response.json().catch(() => null);
    if (response.status === 401) {
      window.location.assign('/login');
    }
    if (!response.ok) {
      const detail = data && typeof data.detail === 'string' ? data.detail : '';
      throw new Error(detail || 'Something went wrong. Try again.');
    }
    return data;
  }

  function showCode(withFocus) {
    passkeyPanel.hidden = true;
    codeForm.hidden = false;
    if (withFocus) {
      codeForm.elements.code.focus();
    }
  }

  function finish(confirmed) {
    const done = settle;
    pending = null;
    settle = null;
    if (!modal.hidden) {
      window.MyPortalUI.closeModal(modal);
    }
    if (done) {
      done(confirmed);
    }
  }

  modal.addEventListener('ui:modal-close', () => finish(false));
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !modal.hidden) {
      event.stopPropagation();
      window.MyPortalUI.closeModal(modal);
    }
  }, true);

  /** Resolves to whether the person is confirmed, asking them if needed. */
  function confirmIdentity() {
    if (pending) {
      return pending;
    }
    pending = new Promise((resolve) => {
      settle = resolve;
    });
    const result = pending;
    call('/auth/confirm')
      .then((state) => {
        if (!state.required || state.confirmed) {
          finish(true);
          return;
        }
        const usePasskey = state.passkey_available && passkeys && passkeys.supportsPasskeys();
        showError('');
        codeForm.reset();
        codeForm.hidden = usePasskey;
        passkeyPanel.hidden = !usePasskey;
        modal.querySelector('[data-confirm-identity-hint]').hidden = state.passkey_available;
        window.MyPortalUI.openModal(modal);
        (usePasskey ? passkeyButton : codeForm.elements.code).focus();
      })
      .catch((error) => {
        window.MyPortalUI.notify(error.message, 'error');
        finish(false);
      });
    return result;
  }

  modal.querySelector('[data-confirm-identity-show-code]').addEventListener('click', () => {
    showError('');
    showCode(true);
  });

  passkeyButton.addEventListener('click', async () => {
    showError('');
    passkeyButton.disabled = true;
    try {
      const options = await call('/auth/confirm/passkey/options', {});
      const credential = await navigator.credentials.get({
        publicKey: passkeys.decodeCredentialOptions(options.public_key),
      });
      await call('/auth/confirm/passkey/verify', {
        challenge_id: options.challenge_id,
        credential: passkeys.serializeCredential(credential),
      });
      finish(true);
    } catch (error) {
      showError(
        error.name === 'NotAllowedError'
          ? 'Your device cancelled the request or it timed out. Try again, or use a code.'
          : passkeys.passkeyErrorMessage(error, error.message),
      );
    } finally {
      passkeyButton.disabled = false;
    }
  });

  codeForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    const code = codeForm.elements.code.value.replace(/\s+/g, '');
    if (!/^\d{6}$/.test(code)) {
      showError('Enter the 6-digit code from your authenticator app.');
      codeForm.elements.code.focus();
      return;
    }
    const button = codeForm.querySelector('[type="submit"]');
    showError('');
    button.disabled = true;
    try {
      await call('/auth/confirm/code', { code });
      finish(true);
    } catch (error) {
      showError(error.message);
      codeForm.elements.code.select();
    } finally {
      button.disabled = false;
    }
  });

  window.fetch = async (input, init) => {
    const response = await send(input, init);
    if (response.status !== 403 || response.headers.get(HEADER) !== 'true') {
      return response;
    }
    return (await confirmIdentity()) ? send(input, init) : response;
  };

  function needsConfirming(form) {
    const name = form.dataset.confirmIdentity;
    if (!name) {
      return true;
    }
    return Array.from(form.elements).filter((field) => field.name === name && field.checked).length > 1;
  }

  // On the window, so this runs before the page's own submit handling, which
  // then sees the form once, after the person has confirmed.
  window.addEventListener(
    'submit',
    (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || !form.hasAttribute('data-confirm-identity')) {
        return;
      }
      if (form.dataset.identityConfirmed === 'true') {
        delete form.dataset.identityConfirmed;
        return;
      }
      if (!needsConfirming(form)) {
        return;
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      const submitter = event.submitter;
      confirmIdentity().then((confirmed) => {
        if (confirmed) {
          form.dataset.identityConfirmed = 'true';
          form.requestSubmit(submitter || undefined);
        }
      });
    },
    true,
  );

  window.MyPortalConfirmIdentity = { confirm: confirmIdentity };
})();
