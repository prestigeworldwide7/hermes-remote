// Real client transport + monitor protocol; only the authority and HID are fixtures.
const { test } = require("node:test");
const a = require("node:assert/strict");
const fs = require("node:fs/promises");
const net = require("node:net");
const path = require("node:path");
const { Controller } = require("../app/controller.cjs");
const { MonitorLink } = require("../app/link.cjs");
const { call } = require("../app/wire.cjs");

async function phone(t, onLease = () => {}, initial = {}) {
  const dir = await fs.mkdtemp(path.join(process.cwd(), ".sock-"));
  const socket = path.join(dir, "s"),
    trace = [];
  let state = {
    phase: "PAUSED",
    epoch: 19,
    monitor_healthy: false,
    arm_requested: true,
    step: "",
    summary: "",
    checking: false,
    pointer: null,
    pending: null,
    handoff: null,
    ...initial,
  };
  let count = 0;
  const link = new MonitorLink({
    progress: () => ++count,
    now: () => 0,
    write: (s) => {
      trace.push(s.trim());
      if (s === "ARM\n")
        queueMicrotask(() => {
          trace.push("READY");
          link.line("READY");
        });
    },
    edge: () => c.revoke("physical_input"),
    fault: () => c.revoke("loss"),
  });
  link.check();
  link.check();
  trace.length = 0;
  const server = net.createServer((conn) => {
    let buf = "";
    conn.on("data", (data) => {
      buf += data;
      if (!buf.endsWith("\n")) return;
      const q = JSON.parse(buf);
      trace.push(q);
      if (q.op === "monitor" && q.healthy) {
        state.monitor_healthy = true;
        onLease(state);
      }
      const ok = q.epoch === undefined || q.epoch === state.epoch;
      if (ok && q.op === "hand_back")
        state = {
          ...state,
          epoch: 20,
          phase: "AGENT_DRIVING",
          arm_requested: false,
        };
      conn.end(
        JSON.stringify({
          ok,
          state,
          ...(ok ? {} : { error: "stale ownership epoch" }),
        }) + "\n",
      );
    });
  });
  await new Promise((r, j) => server.once("error", j).listen(socket, r));
  t.after(async () => {
    await new Promise((r) => server.close(r));
    await fs.rm(dir, { recursive: true, force: true });
  });
  await fs.chmod(socket, 0o600);
  const c = new Controller({
    rpc: (q) => call(socket, q),
    link: () => link,
    publish() {},
  });
  c.reset = false;
  return { c, link, trace };
}

test("phone intent: fresh ARM/READY before the epoch-bound healthy lease and hand_back", async (t) => {
  const { c, link, trace } = await phone(t);
  // A previously armed helper is not READY for this new intent.
  await link.arm();
  trace.length = 0;
  await c.poll();
  a.deepEqual(trace, [
    { op: "status" },
    "DISARM",
    "ARM",
    "READY",
    { op: "monitor", healthy: true, epoch: 19 },
    { op: "hand_back", epoch: 19 },
  ]);
  a.equal(c.state.phase, "AGENT_DRIVING");
});
test("phone request racing a routine heartbeat gets a fresh poll, not a reset or an early lease", async (t) => {
  const { c, trace } = await phone(
    t,
    (s) => {
      if (s.epoch === 18)
        Object.assign(s, {
          epoch: 19,
          phase: "PAUSED",
          arm_requested: true,
          monitor_healthy: false,
        });
    },
    { epoch: 18, phase: "USER_DRIVING", arm_requested: false },
  );
  await c.poll();
  a.ok(!trace.some((q) => q.op === "hand_back"));
  await c.poll();
  a.equal(c.state?.phase, "AGENT_DRIVING");
  a.ok(!trace.some((q) => q.op === "monitor" && q.healthy === false));
});
test("phone release refuses a revoked epoch at the healthy lease", async (t) => {
  const { c, trace } = await phone(t, (s) => {
    s.epoch++;
    s.arm_requested = false;
    s.phase = "USER_DRIVING";
  });
  await c.poll();
  a.ok(trace.includes("READY"));
  a.ok(!trace.some((q) => q.op === "hand_back"));
});
test("a healthy request without an authoritative healthy acknowledgement is not a grant", async (t) => {
  const { c, trace } = await phone(t, (s) => {
    delete s.monitor_healthy;
  });
  await c.poll();
  a.ok(trace.includes("READY"));
  a.ok(!trace.some((q) => q.op === "hand_back"));
});
test("phone release never consumes a pending action appearing at lease acknowledgement", async (t) => {
  const { c, trace } = await phone(t, (s) => {
    s.pending = { id: "p", label: "Fixture", approved: false };
  });
  await c.poll();
  a.ok(trace.includes("READY"));
  a.ok(!trace.some((q) => q.op === "hand_back" || q.op === "approve"));
});
