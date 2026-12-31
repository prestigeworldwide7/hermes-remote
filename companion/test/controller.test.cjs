const { test } = require("node:test"),
  a = require("node:assert/strict");
const { Controller } = require("../app/controller.cjs");
const base = {
  phase: "WAITING_FOR_USER",
  epoch: 5,
  pointer: null,
  handoff: null,
  pending: { id: "one", approved: false, label: "Save" },
  step: "Check the draft",
  checking: false,
  monitor_healthy: true,
  summary: "",
};
function fixture() {
  let state = { ...base };
  let healthy = true,
    armed = false;
  const req = [],
    views = [];
  const link = {
    healthy: () => healthy,
    get armed() {
      return armed;
    },
    disarm() {
      armed = false;
    },
    async arm() {
      armed = true;
    },
  };
  const c = new Controller({
    rpc: async (q) => {
      req.push(q);
      if (q.op === "monitor" && q.healthy === false)
        return { ...base, phase: "PAUSED", pending: null };
      if (q.op === "approve") {
        a.equal(armed, true);
        state = {
          ...state,
          phase: "AGENT_DRIVING",
          epoch: 6,
          pending: { ...state.pending, approved: true },
        };
      }
      return state;
    },
    link: () => link,
    publish: (v) => views.push(v),
  });
  return { c, req, views, link };
}
test("poll parks helper before review and exact approval waits for arm and rereads latest ID", async () => {
  const { c, req, views, link } = fixture();
  await c.poll();
  a.equal(views.at(-1).state.phase, "WAITING_FOR_USER");
  a.equal(link.armed, false);
  const ok = await c.action({ op: "approve", epoch: 5, id: "one" });
  a.equal(ok, true);
  a.equal(link.armed, true);
  a.equal(req.at(-1).op, "approve");
});
test("phone release intent never enables until READY and epoch-bound handback", async () => {
  let state = { ...base, phase: "PAUSED", pending: null, arm_requested: true },
    armed = false;
  const req = [];
  const c = new Controller({
    link: () => ({
      healthy: () => true,
      get armed() {
        return armed;
      },
      async arm() {
        armed = true;
      },
      disarm() {
        armed = false;
      },
    }),
    rpc: async (q) => {
      req.push(q);
      if (q.op === "hand_back") {
        a.equal(armed, true);
        a.equal(q.epoch, state.epoch);
        state = { ...state, arm_requested: false, phase: "AGENT_DRIVING" };
      }
      return state;
    },
    publish() {},
  });
  c.reset = false;
  await c.poll();
  a.equal(c.state.phase, "AGENT_DRIVING");
  a.equal(req.at(-1).op, "hand_back");
});
test("ambiguous reset still reporting a phone intent must not hand back", async () => {
  const { c, req } = fixture();
  c.rpc = async (q) => {
    req.push(q);
    return { ...base, phase: "PAUSED", pending: null, arm_requested: true };
  };
  await c.poll();
  a.equal(c.state, null);
  a.equal(c.reset, true);
  a.ok(!req.some((q) => q.op === "hand_back"));
});
for (const order of [
  ["physical", "shortcut"],
  ["shortcut", "physical"],
]) {
  test(`interrupted phone lease: ${order.join(" then ")} cannot release or approve`, async () => {
    const { c, req, link } = fixture();
    const { shortcut } = require("../app/guard.cjs");
    let s = { ...base, phase: "PAUSED", pending: null, arm_requested: true };
    const lease = Promise.withResolvers(),
      seen = Promise.withResolvers();
    c.reset = false;
    c.rpc = async (q) => {
      req.push(q);
      if (q.op === "monitor" && q.healthy) {
        seen.resolve();
        return lease.promise;
      }
      if (["physical_input", "take_control"].includes(q.op)) {
        s = {
          ...s,
          phase: "USER_DRIVING",
          epoch: s.epoch + 1,
          arm_requested: false,
        };
      }
      return s;
    };
    const poll = c.poll();
    await seen.promise;
    a.equal(link.armed, true);
    const stale = { ...s };
    for (const e of order) {
      if (e === "physical") await c.revoke("physical_input");
      else await c.action({ op: shortcut(c.state) });
    }
    lease.resolve(stale);
    await poll;
    a.equal(c.state.phase, "USER_DRIVING");
    a.equal(link.armed, false);
    a.ok(!req.some((q) => q.op === "hand_back" || q.op === "approve"));
  });
}
test("socket failure must not disarm while a coordinator grant may still be outstanding", async () => {
  const { c, link } = fixture();
  await link.arm();
  c.state = { ...base, phase: "AGENT_DRIVING", pending: null };
  c.reset = false;
  c.rpc = async () => {
    throw Error("offline");
  };
  await c.poll();
  a.equal(link.armed, true);
  a.equal(c.state, null);
});
test("failed revocation must not be treated as a successful reset by a status read", async () => {
  const { c, req } = fixture();
  c.rpc = async (q) => {
    req.push(q);
    if (q.op === "monitor" && q.healthy === false) throw Error("unreachable");
    return { ...base, phase: "USER_DRIVING", pending: null };
  };
  await c.poll();
  a.equal(c.reset, true);
  a.equal(c.state, null);
  a.ok(!req.some((q) => q.healthy === true));
});
test("poll loss immediately clears stale UI state and next reconnect revokes old grant first", async () => {
  const { c, views, req } = fixture();
  await c.poll();
  const rpc = c.rpc;
  c.rpc = async () => {
    throw Error();
  };
  await c.poll();
  a.equal(views.at(-1).state, null);
  c.rpc = rpc;
  const index = req.length;
  await c.poll();
  a.deepEqual(req[index], { op: "monitor", healthy: false });
});
