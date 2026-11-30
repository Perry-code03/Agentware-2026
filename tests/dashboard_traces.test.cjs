const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

const dashboard = readFileSync(join(__dirname, "../src/dashboard.html"), "utf8");
const helpers = dashboard.slice(dashboard.indexOf("function traceLabel("), dashboard.indexOf("function traceMessage("));
const ui = vm.createContext({ Option: class { constructor(text, value) { Object.assign(this, { text, value }); } } });
vm.runInContext(helpers, ui);

test("timestamp labels start in UTC and display the reader's local date across midnight and DST", () => {
  const format = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", year: "numeric", month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", second: "2-digit", timeZoneName: "short"
  });
  for (const [stamp, utc] of [
    ["20261130_003005", "2026-11-30T00:30:05Z"],
    ["20261101_053000", "2026-11-01T05:30:00Z"],
    ["20261101_063000", "2026-11-01T06:30:00Z"]
  ]) {
    assert.equal(ui.traceLabel("run_" + stamp + "_1234abcd.jsonl", format), format.format(new Date(utc)));
  }
});

test("same-second runs keep distinct human labels and their exact file values across refreshes", () => {
  const files = ["b", "a"].map(suffix => ({ filename: "run_20261130_092500_" + suffix + ".jsonl" }));
  const options = ui.traceChoices(files);
  assert.equal(options[0].value, files[0].filename);
  assert.equal(options[1].value, files[1].filename);
  assert.match(options[0].text, /^Run 2 · /);
  assert.match(options[1].text, /^Run 1 · /);
  assert.doesNotMatch(options[0].text, /jsonl|\[|\]|_|20261130/);
  assert.equal(ui.traceChoices(files.reverse())[0].text, options[1].text);
});

test("legacy filenames have readable labels and malformed dates do not silently roll over", () => {
  const options = ui.traceChoices([
    { filename: "run_manual-review.jsonl" }, { filename: "run_20260231_100000_abcd.jsonl" }
  ]);
  assert.equal(options[0].text, "Manual review");
  assert.doesNotMatch(options[1].text, /Mar|Invalid Date|jsonl|_/);
});
