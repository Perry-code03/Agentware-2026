const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');

const dashboard = readFileSync(join(__dirname, '../src/dashboard.html'), 'utf8');
const section = (start, end) => dashboard.slice(dashboard.indexOf(start), dashboard.indexOf(end));
const panelCode = section('/* Mock Gmail Sandbox UI */', '/* Events & Pipeline */');
const previewCode = section('function loadPreviewState()', 'function runSimulatedDemo(');
const refreshCode = section('async function refreshMockMail()', '/* Live FastAPI Sync */');

function panel(previewMode) {
  const elements = new Map();
  const byId = id => {
    if (!elements.has(id)) elements.set(id, {
      dataset: {}, style: {}, classList: { toggle() {} },
      addEventListener(type, fn) { this[type] = fn; },
      querySelectorAll: () => [], setAttribute() {}, append() {}, replaceChildren() {},
    });
    return elements.get(id);
  };
  const buttons = Array.from(dashboard.matchAll(/data-mock-send="(\w+)"/g), ([, kind]) => {
    const button = byId(kind);
    button.dataset.mockSend = kind;
    return button;
  });
  const noop = () => {};
  const toasts = [];
  const ui = {
    previewMode, byId, node: () => byId(Symbol()), confirm: () => true,
    document: { querySelectorAll: selector => selector === '[data-mock-send]' ? buttons : [] },
    mockState: {}, mockSignature: null, googleConnected: false,
    money: (amount, currency) => `${currency} ${amount.toFixed(2)}`,
    rulesForm: { elements: new Proxy({}, { get: () => ({}) }) },
    setCurrencyMetric: noop, showBills: noop, showOverviewBills: noop, approvalRow: noop,
    updatePendingCounts: noop, setRunStatus: noop, setStatus: noop,
    toast: message => toasts.push(message),
    request: () => assert.fail('The offline preview tried to contact the server'),
  };
  vm.createContext(ui);
  vm.runInContext(panelCode + refreshCode + previewCode, ui);
  if (previewMode) ui.loadPreviewState();
  return { ui, byId, toasts, click: kind => byId(kind).click() };
}

test('a declined live send presents the server message and its latest counters', async () => {
  const { ui, byId, toasts, click } = panel(false);
  const progress = { normal: { sent: 6, total: 6 }, trial: { sent: 2, total: 3 }, trap: { sent: 0, total: 4 } };
  const message = 'All 6 sample normal bills sent — click Reset Ledger to replay';
  const replies = {
    '/mock-mail/send?kind=normal': { status: 'NOT_QUEUED', message, progress },
    '/mock-mail': { inbox: [], drafts: [], progress }, '/mail-mode': { mode: 'mock' }, '/google/status': {},
  };
  ui.request = async url => replies[url];
  await click('normal');
  assert.equal(byId('mock-note').textContent, message);
  assert.equal(byId('mock-normal-progress').textContent, '(6/6)');
  assert.equal(byId('mock-trial-progress').textContent, '(2/3)');
  assert.ok(toasts.every(text => !text.startsWith('Queued')));
});

test('live counters follow mailbox progress across refresh, successful send and Clear', async () => {
  const { ui, byId, click } = panel(false);
  let sent = 4;
  ui.request = async url => {
    if (url === '/mock-mail/send?kind=normal') { sent++; return {status:'QUEUED'}; }
    if (url === '/mock-mail') return {inbox:[], drafts:[], progress:{normal:{sent, total:6}}};
    if (url === '/mail-mode') return {mode:'mock'};
    return {};
  };
  await ui.refreshMockMail();
  assert.equal(byId('mock-normal-progress').textContent, '(4/6)');
  await click('normal');
  assert.equal(byId('mock-normal-progress').textContent, '(5/6)');
  await click('mock-clear');
  assert.equal(byId('mock-normal-progress').textContent, '(5/6)');
});

test('offline pools exhaust independently, survive Clear, and replay on ledger reset', async () => {
  const { ui, byId, click } = panel(true);
  for (const [kind, count, label] of [['normal', 6, 'sample normal bills'], ['trial', 3, 'sample trial bills'], ['trap', 4, 'security trap scenarios']]) {
    const subjects = new Set();
    for (let sent = 1; sent <= count; sent++) {
      await click(kind);
      subjects.add(ui.mockState.inbox[0].subject);
      assert.equal(byId(`mock-${kind}-progress`).textContent, `(${sent}/${count})`);
    }
    assert.equal(subjects.size, count);
    await click('mock-clear');
    await click(kind);
    assert.equal(ui.mockState.inbox.length, 0);
    assert.equal(byId('mock-note').textContent, `All ${count} ${label} sent — click Reset Ledger to replay`);
  }
  ui.loadPreviewState();
  await click('normal');
  assert.match(ui.mockState.inbox[0].subject, /AirNet Fiber Broadband/);
  assert.equal(byId('mock-normal-progress').textContent, '(1/6)');
});

test('offline duplicate and hike follow the latest normal even after the mailbox is cleared', async () => {
  const { ui, byId, click } = panel(true);
  await click('hike');
  assert.match(ui.mockState.inbox[0].subject, /AirNet Fiber Broadband.*1998\.75/);
  await click('duplicate');
  assert.equal(byId('mock-note').textContent, 'Send a Normal Bill first to test duplicate detection');
  await click('normal');
  await click('hike');
  assert.match(ui.mockState.inbox[0].subject, /AirNet Fiber Broadband.*2498\.44/);
  await click('normal');
  const latest = ui.mockState.inbox[0];
  await click('trial');
  await click('mock-clear');
  await click('hike');
  assert.match(ui.mockState.inbox[0].subject, /TeleWave Mobile Postpaid.*623\.75/);
  await click('hike');
  assert.match(ui.mockState.inbox[0].subject, /TeleWave Mobile Postpaid.*779\.69/);
  await click('duplicate');
  assert.equal(ui.mockState.inbox[0].subject, latest.subject);
  assert.equal(ui.mockState.inbox[0].sender, latest.sender);
  assert.equal(byId('mock-normal-progress').textContent, '(2/6)');
});
