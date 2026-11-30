const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

const dashboard = readFileSync(join(__dirname, "../src/dashboard.html"), "utf8");
const beginRun = dashboard.slice(dashboard.indexOf("function beginRun("), dashboard.indexOf("/* Actions */"));
const settle = () => new Promise(resolve => setImmediate(resolve));

function dashboardRun(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let source;
  class EventSource extends EventTarget {
    static OPEN = 1;
    readyState = 0;
    constructor() { super(); source = this; }
    close() { this.readyState = 2; }
  }
  const ui = {
    EventSource, AbortSignal, setTimeout, clearTimeout, runId: null, stream: null,
    recentReports: [], eventsReceived: [], status: "", requests: [], outcomes: [],
    state: { run_id: "r1", active: true },
    byId: () => ({ textContent: ui.status }),
    resetRunView: id => { ui.runId = id; ui.status = "Watchdog running…"; },
    setStatus: text => { ui.status = text; },
    syncControls() {}, setRunStatus() {}, refresh: async () => {},
    finishRun: (id, done) => { ui.outcomes.push(done); ui.status = "Run complete."; },
    request: async url => {
      ui.requests.push(url);
      if (ui.unavailable) throw new Error("offline");
      if (url === "/status") return ui.state;
      return { status: ui.state.active ? "RUNNING" : "READY", outcome: { status: "BLOCKED" } };
    },
  };
  vm.runInNewContext(beginRun + '\nbeginRun("r1", true);', ui);
  return { ui, source };
}

test("a continuous outage needs two seconds and a fresh RUNNING confirmation", async t => {
  const { ui, source } = dashboardRun(t);
  source.onerror();
  assert.ok(ui.requests.length, "status check starts immediately");
  await settle();
  t.mock.timers.tick(1999);
  assert.doesNotMatch(ui.status, /reconnecting/i);
  t.mock.timers.tick(1);
  await settle();
  assert.ok(ui.requests.length >= 2, "status checked again after the grace period");
  assert.match(ui.status, /reconnecting/i);
  ui.state = { run_id: "r1", active: false };
  ui.stream.observeStatus(ui.state);
  await settle();
  assert.equal(source.readyState, 2);
  assert.equal(ui.status, "Run complete.");
  assert.equal(ui.outcomes[0].status, "BLOCKED");
});

test("unavailable status and a recovered connection never show a reconnect warning", async t => {
  const { ui, source } = dashboardRun(t);
  ui.unavailable = true;
  source.onerror();
  await settle();
  t.mock.timers.tick(2000);
  await settle();
  // A dashboard poll already in flight when the connection broke can finish late.
  ui.stream.observeStatus({run_id:"r1", active:true});
  assert.doesNotMatch(ui.status, /reconnecting/i);
  ui.unavailable = false;
  source.readyState = 1;
  source.onopen();
  source.readyState = 0;
  source.onerror();
  t.mock.timers.tick(1500);
  source.readyState = 1;
  source.onopen();
  t.mock.timers.tick(501);
  await settle();
  assert.doesNotMatch(ui.status, /reconnecting/i);
  assert.equal(ui.outcomes.length, 0);
});

for (const name of ["run_end", "done"]) {
  test(`the ${name} event finalizes the run even during the grace period`, async t => {
    const { ui, source } = dashboardRun(t);
    source.onerror();
    source.dispatchEvent(new MessageEvent(name, { data: '{"status":"FAILED","exit_code":1}' }));
    t.mock.timers.tick(2000);
    await settle();
    assert.equal(source.readyState, 2);
    assert.deepEqual(ui.outcomes.map(o => o.status), ["FAILED"]);
    assert.doesNotMatch(ui.status, /reconnecting/i);
  });
}

test("an EOF after completion closes immediately and finalizes only once", async t => {
  const { ui, source } = dashboardRun(t);
  ui.state.active = false;
  source.onerror();
  await settle();
  assert.equal(source.readyState, 2);
  for (const name of ["run_end", "done"]) {
    source.dispatchEvent(new MessageEvent(name, { data: '{"status":"COMPLETED"}' }));
  }
  t.mock.timers.tick(2500);
  assert.equal(ui.outcomes.length, 1);
  assert.doesNotMatch(ui.status, /reconnecting/i);
});
