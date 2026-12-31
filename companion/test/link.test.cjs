const { test } = require("node:test"),
  a = require("node:assert/strict");
const { MonitorLink } = require("../app/link.cjs");
function context() {
  let n = 0,
    now = 1000,
    lost = 0,
    edges = 0;
  const lines = [];
  const l = new MonitorLink({
    write: (s) => lines.push(s),
    progress: () => n,
    edge: () => edges++,
    fault: () => lost++,
    now: () => now,
  });
  l.check();
  n++;
  l.check();
  return {
    l,
    lines,
    advance: (dt) => (now += dt),
    stats: () => ({ lost, edges }),
  };
}
test("only READY after ARM opens gate; stalled syscall progress expires even on an open pipe", async () => {
  const { l, lines, advance, stats } = context();
  a.equal(l.healthy(), true);
  const p = l.arm();
  a.equal(l.armed, false);
  a.equal(lines.at(-1), "ARM\n");
  l.line("READY");
  await p;
  a.equal(l.armed, true);
  l.check();
  a.equal(lines.at(-1), "ARM\n");
  advance(1500);
  l.check();
  a.equal(l.healthy(), false);
  a.equal(stats().lost, 1);
});
test("only disarmed loop receives a silent DISARM probe; input is a single revocation edge", async () => {
  const { l, lines, stats } = context();
  a.equal(l.armed, false);
  a.deepEqual(lines, ["DISARM\n", "DISARM\n"]);
  const p = l.arm();
  l.check();
  a.equal(lines.at(-1), "ARM\n");
  l.line("READY");
  await p;
  l.line("INPUT");
  a.equal(l.armed, false);
  a.equal(stats().edges, 1);
  l.line("INPUT");
  a.equal(stats().edges, 1);
});
