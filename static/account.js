// Account dialog for hosted sessions: device list, device links and logout.
// Pages call window.setupAccountButton(button, session) once the session is known.
(() => {
  const dateFormat = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium'});
  let dialog;
  let parts;
  let countdown;

  function expiryText(seconds) {
    return `expires in ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  }

  function formatDate(seconds) {
    return seconds ? dateFormat.format(new Date(seconds * 1000)) : 'unknown';
  }

  async function request(url, options) {
    const response = await fetch(url, options);
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.detail || 'Request failed');
    }
    return response.status === 204 ? null : response.json();
  }

  function build(userName) {
    dialog = document.createElement('dialog');
    dialog.className = 'app-dialog account-dialog';
    dialog.setAttribute('aria-labelledby', 'account-title');
    dialog.innerHTML = `<h2 id="account-title">Account</h2>
      <p class="app-dialog-note" data-account-user></p>
      <h3 id="account-devices-title">Signed-in devices</h3>
      <ul class="device-list" aria-labelledby="account-devices-title" data-account-devices></ul>
      <section class="device-link" data-account-link aria-labelledby="device-link-title" hidden>
        <h3 id="device-link-title">Link a device</h3>
        <img data-account-qr alt="QR code for the device link" width="185" height="185">
        <p class="app-dialog-note">Scan the code with the new device, or copy the link to it.
          It signs in as you, works once, and <span data-account-expiry role="timer"></span>.</p>
        <div class="device-link-copy">
          <input type="text" readonly aria-label="Device link" data-account-url>
          <button type="button" data-account-copy>Copy</button>
        </div>
      </section>
      <p class="app-dialog-note" data-account-status role="status" aria-live="polite"></p>
      <p data-account-error role="alert"></p>
      <div class="app-dialog-actions">
        <button type="button" data-account-create>Link a device</button>
        <button type="button" data-account-logout>Log out</button>
        <button type="button" data-account-close>Close</button>
      </div>`;
    document.body.append(dialog);
    const $ = selector => dialog.querySelector(selector);
    parts = {
      devices: $('[data-account-devices]'),
      link: $('[data-account-link]'),
      qr: $('[data-account-qr]'),
      expiry: $('[data-account-expiry]'),
      url: $('[data-account-url]'),
      copy: $('[data-account-copy]'),
      status: $('[data-account-status]'),
      error: $('[data-account-error]'),
      create: $('[data-account-create]'),
    };
    $('[data-account-user]').textContent = `Signed in as ${userName}.`;
    $('[data-account-close]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', hideLink);
    parts.create.addEventListener('click', () => run(createLink));
    parts.copy.addEventListener('click', () => run(copyLink));
    parts.url.addEventListener('focus', () => parts.url.select());
    $('[data-account-logout]').addEventListener('click', event => run(async () => {
      event.target.disabled = true;
      try {
        await window.beforeAppLogout?.();
        await request('/api/logout', {method: 'POST'});
        location.href = '/';
      } finally {
        event.target.disabled = false;
      }
    }));
  }

  async function run(action) {
    parts.error.textContent = parts.status.textContent = '';
    try {
      await action();
    } catch (error) {
      parts.error.textContent = error.message;
    }
  }

  function renderDevices(sessions) {
    const ordered = [...sessions].sort((a, b) => b.current - a.current);
    parts.devices.replaceChildren(...ordered.map(session => {
      const item = document.createElement('li');
      const text = document.createElement('div');
      const name = document.createElement('strong');
      const meta = document.createElement('small');
      name.textContent = session.label;
      meta.textContent = [
        session.current ? 'This device' : `Last active ${formatDate(session.last_seen_at)}`,
        `signed in ${formatDate(session.created_at)}`,
      ].join(' · ');
      text.append(name, meta);
      item.append(text);
      if (!session.current) {
        const revoke = document.createElement('button');
        revoke.type = 'button';
        revoke.textContent = 'Sign out';
        revoke.setAttribute('aria-label', `Sign out ${session.label}`);
        revoke.addEventListener('click', () => run(async () => {
          revoke.disabled = true;
          try {
            await request(`/api/sessions/${session.id}`, {method: 'DELETE'});
            await refreshDevices();
          } finally {
            revoke.disabled = false;
          }
        }));
        item.append(revoke);
      }
      return item;
    }));
  }

  async function refreshDevices() {
    const {sessions} = await request('/api/sessions');
    renderDevices(sessions);
    return sessions;
  }

  function hideLink() {
    clearInterval(countdown);
    parts.link.hidden = true;
    parts.url.value = '';
    parts.qr.removeAttribute('src');
    parts.create.textContent = 'Link a device';
  }

  async function createLink() {
    parts.create.disabled = true;
    try {
      const link = await request('/api/device-links', {method: 'POST'});
      const knownDevices = new Set((await refreshDevices()).map(session => session.id));
      clearInterval(countdown);
      parts.qr.src = link.qr;
      parts.url.value = link.url;
      parts.copy.textContent = 'Copy';
      parts.link.hidden = false;
      parts.create.textContent = 'New link';
      const expiresAt = Date.now() + link.expires_in * 1000;
      const tick = async () => {
        const left = Math.max(0, Math.round((expiresAt - Date.now()) / 1000));
        if (!left) {
          hideLink();
          parts.status.textContent = 'The device link expired.';
          return;
        }
        parts.expiry.textContent = expiryText(left);
        if (left % 5) return;
        // A redeemed link is spent, so close it once the new device shows up.
        const added = (await refreshDevices().catch(() => []))
          .find(session => !knownDevices.has(session.id));
        if (added && !parts.link.hidden) {
          hideLink();
          parts.status.textContent = `${added.label} is now signed in.`;
        }
      };
      parts.expiry.textContent = expiryText(link.expires_in);
      countdown = setInterval(tick, 1000);
    } finally {
      parts.create.disabled = false;
    }
  }

  async function copyLink() {
    await navigator.clipboard.writeText(parts.url.value);
    parts.copy.textContent = 'Copied';
  }

  window.setupAccountButton = (button, session) => {
    button.hidden = !(session.hosted && session.user);
    if (button.hidden) return;
    button.setAttribute('aria-haspopup', 'dialog');
    button.addEventListener('click', () => {
      if (!dialog) build(session.user.name);
      dialog.showModal();
      run(refreshDevices);
    });
  };
})();
