const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function setup(responses, {blockPopups = false, stored = null, connect = null} = {}) {
  class Element {
    constructor() { this.hidden = true; this.attributes = {}; this.listeners = {}; this.classList = {toggle() {}}; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    closest() { return this; }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
  }
  const message = new Element();
  const link = new Element();
  const dismiss = new Element();
  const box = new Element();
  box.querySelector = selector => selector.includes('message') ? message : selector.includes('dismiss') ? dismiss : link;
  const button = new Element();
  button.dataset = {rmmRemote: 'meshcentral', rmmRemoteAsset: '10', rmmRemoteName: 'PC'};
  const clicks = [];
  const opened = [];
  const requests = [];
  const timers = [];
  // A tab reserved on the click: about:blank until MyPortal sends it to MeshCentral.
  const tab = {closed: false, opener: {}, document: {title: '', body: {textContent: ''}}, location: {},
    close() { this.closed = true; }};
  tab.location.replace = url => { tab.location.href = url; };
  // sessionStorage for this tab; a reload keeps it.
  const storage = {items: stored ? {'myportal.rmm.remoteSession': JSON.stringify(stored)} : {},
    getItem(key) { return Object.prototype.hasOwnProperty.call(this.items, key) ? this.items[key] : null; },
    setItem(key, value) { this.items[key] = String(value); },
    removeItem(key) { delete this.items[key]; }};
  // Connect on a finished activation run in the script runs table.
  const connectButton = new Element();
  connectButton.dataset = connect || {};
  connectButton.closest = selector => selector === '[data-rmm-remote-connect]' ? connectButton : null;
  const runRow = {querySelector: () => connectButton};
  const window = {location: {}, sessionStorage: storage,
    open: (...args) => { opened.push(args); return blockPopups ? null : tab; }};
  const document = {
    addEventListener: (name, callback) => { if (name === 'click') clicks.push(callback); },
    querySelector: selector => selector === '[data-rmm-remote-status]' ? box
      : selector.startsWith('[data-rmm-run-row=') ? runRow : null,
    querySelectorAll: selector => [
      ...(selector.split(', ').includes('[data-rmm-remote]') ? [button] : []),
      ...(selector.split(', ').includes('[data-rmm-remote-connect]') ? [connectButton] : []),
    ],
  };
  vm.runInNewContext(fs.readFileSync('app/static/js/rmm_remote_control.js', 'utf8'), {
    window, document, Element,
    fetch: async (url, options) => {
      requests.push({url, options});
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return {ok: true, json: async () => ({session: next})};
    },
    setTimeout: callback => { timers.push(callback); return timers.length; },
    clearTimeout() {},
  });
  return {message, link, button, box, dismiss, opened, window, requests, tab, storage, connectButton,
    click: async () => { for (const click of clicks) await click({target: button, preventDefault() {}}); },
    clickConnect: async () => {
      for (const click of clicks) await click({target: connectButton, preventDefault() {}});
    },
    settle: () => new Promise(resolve => setImmediate(resolve)),
    poll: async () => { timers.shift()(); await new Promise(resolve => setImmediate(resolve)); },
  };
}
const openUrl = 'https://mesh.example.com/?login=test&filter=PC';
const activating = {id: 1, label: 'MeshCentral', status: 'activating', run_status: 'running', open_url: openUrl};
const ready = {label: 'MeshCentral', status: 'ready', launch_url: 'https://mesh.example.com/?login=test'};

test('opens MeshCentral on the click while the script runs, with progress on the page', async () => {
  const app = setup([activating, ready]);
  await app.click();
  assert.deepEqual(app.opened, [['', '_blank']]);
  assert.equal(app.tab.opener, null);
  assert.equal(app.tab.location.href, openUrl);
  assert.equal(app.message.textContent,
    'Switching on MeshCentral on PC: the script is running… MeshCentral is open in a new tab.');
  await app.poll();
  // The open tab is left alone; the link goes straight to the session.
  assert.equal(app.opened.length, 1);
  assert.equal(app.tab.location.href, openUrl);
  assert.equal(app.tab.closed, false);
  assert.equal(app.link.href, ready.launch_url);
  assert.equal(app.link.hidden, false);
  assert.match(app.message.textContent, /ready on PC.*go straight to it/);
  assert.equal(app.button.disabled, false);
});

test('offers MeshCentral as a link on the page when the browser blocks the tab', async () => {
  const app = setup([activating, ready], {blockPopups: true});
  await app.click();
  assert.equal(app.link.href, openUrl);
  assert.equal(app.link.hidden, false);
  await app.poll();
  assert.deepEqual(app.opened, [['', '_blank']]);
  assert.equal(app.link.href, ready.launch_url);
  assert.match(app.message.textContent, /ready.*use the link/i);
});

for (const failure of [{...activating, status: 'failed', error: 'Installation failed'}, new Error('Network failed')]) {
  test('failed activation leaves MeshCentral open: ' + (failure.error || failure.message), async () => {
    const app = setup([activating, failure]);
    await app.click();
    await app.poll();
    assert.equal(app.opened.length, 1);
    assert.equal(app.tab.closed, false);
    assert.equal(app.button.disabled, false);
    assert.match(app.message.textContent, /failed/);
  });
}

test('a failed start closes the reserved tab', async () => {
  const app = setup([new Error('MeshCentral is not configured')]);
  await app.click();
  assert.equal(app.tab.closed, true);
  assert.equal(app.tab.location.href, undefined);
  assert.equal(app.link.hidden, true);
  assert.match(app.message.textContent, /not configured/);
});

test('immediately ready session sends the reserved tab to its actual URL', async () => {
  const app = setup([ready]);
  await app.click();
  assert.equal(app.tab.location.href, ready.launch_url);
});

test('invalid launch URL never reaches a tab', async () => {
  const app = setup([{...ready, launch_url: 'javascript:alert(1)'}]);
  await app.click();
  assert.equal(app.tab.closed, true);
  assert.equal(app.tab.location.href, undefined);
  assert.equal(app.link.hidden, true);
  assert.match(app.message.textContent, /cannot open/);
});

test('invalid open URL never reaches a tab', async () => {
  const app = setup([{...activating, open_url: 'javascript:alert(1)'}]);
  await app.click();
  assert.equal(app.tab.closed, true);
  assert.equal(app.tab.location.href, undefined);
  assert.equal(app.link.hidden, true);
});

test('MeshCentral registry option sends its mode', async () => {
  const app = setup([{...ready, mode: 'registry', mode_label: 'Registry'}]);
  app.button.dataset.rmmRemoteMode = 'registry';
  await app.click();
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {provider: 'meshcentral', mode: 'registry'});
  assert.match(app.message.textContent, /MeshCentral registry/);
});

test('RustDesk continues to launch through its protocol handler', async () => {
  const app = setup([{label: 'RustDesk', status: 'ready', launch_url: 'rustdesk://connection/new/123'}]);
  app.button.dataset.rmmRemote = 'rustdesk';
  await app.click();
  assert.equal(app.opened.length, 0);
  assert.equal(app.window.location.href, 'rustdesk://connection/new/123');
});


test('RustDesk prompt option sends its mode and launches without a password', async () => {
  const app = setup([{label: 'RustDesk', mode: 'remote_prompt', mode_label: 'Remote desktop (Prompt)',
    status: 'ready', launch_url: 'rustdesk://connection/new/123'}]);
  app.button.dataset.rmmRemote = 'rustdesk';
  app.button.dataset.rmmRemoteMode = 'remote_prompt';
  await app.click();
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {provider: 'rustdesk', mode: 'remote_prompt'});
  assert.equal(app.window.location.href, 'rustdesk://connection/new/123');
  assert.match(app.message.textContent, /remote desktop \(prompt\)/);
});

test('RustDesk menu offers only the sessions the company allows', () => {
  class Node {
    constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.classList = {add() {}}; }
    setAttribute(key, value) { this.attributes[key] = value; }
    append(...items) { this.children.push(...items.filter(item => typeof item === 'object')); }
    prepend(...items) { this.children.unshift(...items.filter(item => typeof item === 'object')); }
    querySelector(selector) { return selector === 'summary' ? this.children.find(child => child.tag === 'summary') : null; }
  }
  const window = {};
  const document = {createElement: tag => new Node(tag), addEventListener() {}, querySelector: () => null, querySelectorAll: () => []};
  vm.runInNewContext(fs.readFileSync('app/static/js/rmm_remote_control.js', 'utf8'), {window, document, Element: Node});
  const modesOf = providers => {
    const wrapper = window.MyPortalRmm.assetActions(7, 'PC', providers);
    const panel = wrapper.children[0].children.find(child => child.tag === 'div');
    return panel.children.map(item => item.attributes['data-rmm-remote-mode']);
  };
  const restricted = [{provider: 'rustdesk', label: 'RustDesk', modes: [
    {mode: 'remote_prompt', label: 'Remote desktop (Prompt)'},
    {mode: 'file_transfer', label: 'File transfer'},
    {mode: 'terminal', label: 'Terminal'},
  ]}];
  assert.deepEqual(modesOf(restricted), ['remote_prompt', 'file_transfer', 'terminal']);
  // Older payloads without modes keep every session.
  assert.deepEqual(modesOf([{provider: 'rustdesk', label: 'RustDesk'}]),
    ['remote', 'remote_prompt', 'file_transfer', 'terminal']);
});

test('the status box can be dismissed and stays closed while the session finishes', async () => {
  const app = setup([{...activating, label: 'RustDesk', open_url: ''},
    {label: 'RustDesk', status: 'ready', launch_url: 'rustdesk://connection/new/123'}]);
  app.button.dataset.rmmRemote = 'rustdesk';
  await app.click();
  assert.equal(app.box.hidden, false);
  app.dismiss.listeners.click();
  assert.equal(app.box.hidden, true);
  await app.poll();
  assert.equal(app.window.location.href, 'rustdesk://connection/new/123');
  assert.equal(app.box.hidden, true);
  // Starting another session shows the box again.
  await app.click();
  assert.equal(app.box.hidden, false);
});

const rustdeskActivating = {id: 7, run_id: 70, label: 'RustDesk', status: 'activating', run_status: 'running'};
const rustdeskReady = {id: 7, run_id: 70, label: 'RustDesk', mode: 'remote', status: 'ready',
  launch_url: 'rustdesk://connection/new/123?password=x'};

test('a reload while the script runs picks the session up and still opens it', async () => {
  // First page: the session is switching on and is remembered for the tab.
  const before = setup([rustdeskActivating], {});
  before.button.dataset = {rmmRemote: 'rustdesk', rmmRemoteAsset: '10', rmmRemoteName: 'PC'};
  await before.click();
  const stored = JSON.parse(before.storage.getItem('myportal.rmm.remoteSession'));
  assert.equal(stored.id, 7);
  assert.equal(stored.target, ' on PC');

  // Reloaded page: progress shows again and RustDesk opens once the device reports back.
  const after = setup([rustdeskActivating, rustdeskReady], {stored});
  await after.settle();
  assert.equal(after.requests[0].url, '/api/rmm/remote-sessions/7');
  assert.match(after.message.textContent, /Switching on RustDesk on PC: the script is running/);
  assert.equal(after.box.hidden, false);
  assert.equal(after.button.disabled, true);
  await after.poll();
  assert.equal(after.window.location.href, rustdeskReady.launch_url);
  assert.equal(after.link.href, rustdeskReady.launch_url);
  assert.equal(after.link.hidden, false);
  assert.equal(after.button.disabled, false);
  assert.equal(after.connectButton.hidden, false);
  assert.equal(after.storage.getItem('myportal.rmm.remoteSession'), null);
});

test('a remembered session that is too old is forgotten', async () => {
  const app = setup([], {stored: {id: 7, startedAt: Date.now() - 11 * 60 * 1000, target: ''}});
  await app.settle();
  assert.equal(app.requests.length, 0);
  assert.equal(app.storage.getItem('myportal.rmm.remoteSession'), null);
});

const connectData = {rmmRemoteConnect: '7', rmmRemoteConnectProvider: 'rustdesk', rmmRemoteConnectMode: 'remote',
  rmmRemoteConnectAsset: '10', rmmRemoteConnectName: 'PC'};

test('Connect opens the last session again while its link lasts', async () => {
  const app = setup([rustdeskReady], {connect: connectData});
  await app.clickConnect();
  assert.equal(app.requests.length, 1);
  assert.equal(app.requests[0].url, '/api/rmm/remote-sessions/7');
  assert.equal(app.window.location.href, rustdeskReady.launch_url);
  assert.match(app.message.textContent, /RustDesk is opening on PC/);
});

test('Connect switches on a new session of the same kind once the last one has ended', async () => {
  const ended = {...rustdeskReady, status: 'expired', launch_url: null};
  const app = setup([ended, {...rustdeskActivating, id: 8, run_id: 80}, {...rustdeskReady, id: 8, run_id: 80}],
    {connect: connectData});
  await app.clickConnect();
  assert.equal(app.requests[1].url, '/api/rmm/assets/10/remote-control');
  assert.deepEqual(JSON.parse(app.requests[1].options.body), {provider: 'rustdesk', mode: 'remote'});
  assert.match(app.message.textContent, /Switching on RustDesk on PC/);
  await app.poll();
  assert.equal(app.window.location.href, rustdeskReady.launch_url);
});
