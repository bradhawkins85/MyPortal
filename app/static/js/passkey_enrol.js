/* The page a super admin sees when a passkey is required and they have none. */
(function () {
  const root = document.getElementById('passkey-enrol-root');
  const form = document.getElementById('passkey-enrol-form');
  if (!root || !form) {
    return;
  }
  const passkeys = window.MyPortalPasskeyUtils;
  const errorBox = root.querySelector('[data-passkey-error]');
  const submitButton = root.querySelector('[data-passkey-submit]');

  function showError(message) {
    errorBox.textContent = message || '';
    errorBox.hidden = !message;
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    });
    const data = response.status === 204 ? null : await response.json().catch(() => null);
    if (!response.ok) {
      const detail = data && typeof data.detail === 'string' ? data.detail : '';
      throw new Error(detail || 'Something went wrong. Try again.');
    }
    return data;
  }

  if (!passkeys || !passkeys.supportsPasskeys()) {
    root.querySelector('[data-passkey-unsupported]').hidden = false;
    submitButton.disabled = true;
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const name = form.elements.name.value.trim();
    const password = form.elements.currentPassword.value;
    if (!name || !password) {
      showError(name ? 'Enter your current password.' : 'Enter a name for the passkey.');
      (name ? form.elements.currentPassword : form.elements.name).focus();
      return;
    }
    showError('');
    submitButton.disabled = true;
    submitButton.textContent = 'Waiting for your device…';
    try {
      const options = await post('/auth/passkeys/register/options', { current_password: password });
      const credential = await navigator.credentials.create({
        publicKey: passkeys.decodeCredentialOptions(options.public_key),
      });
      await post('/auth/passkeys/register/verify', {
        challenge_id: options.challenge_id,
        name,
        credential: passkeys.serializeCredential(credential),
      });
      window.location.assign('/');
    } catch (error) {
      showError(
        error.name === 'NotAllowedError'
          ? 'Your device cancelled the request or it timed out. Try again.'
          : passkeys.passkeyErrorMessage(error, error.message),
      );
      submitButton.disabled = false;
      submitButton.textContent = 'Add passkey';
    }
  });

  root.querySelector('[data-logout]').addEventListener('click', async () => {
    try {
      await fetch('/auth/logout', { method: 'POST' });
    } finally {
      window.location.assign('/login');
    }
  });
})();
