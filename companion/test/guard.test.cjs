const { test } = require("node:test"),
  a = require("node:assert/strict");
const { plan, guard, shortcut } = require("../app/guard.cjs");
const s = { phase: "AGENT_DRIVING", epoch: 3, pending: null };
test("no region exemption: agent ownership is armed; review is inert only with coordinator barrier", () => {
  a.equal(plan(s), "ARM");
  a.equal(plan({ ...s, pending: { approved: false } }), "ARM");
  a.equal(
    plan({ ...s, phase: "WAITING_FOR_USER", pending: { approved: false } }),
    "DISARM",
  );
});
test("no implicit approvals: snapshot id and epoch must match an inert proposal", () => {
  const wait = {
    ...s,
    phase: "WAITING_FOR_USER",
    pending: { id: "p", approved: false },
  };
  const action = { op: "approve", id: "p", epoch: 3 };
  a.deepEqual(guard(wait, action, true), { op: "approve", id: "p" });
  for (const [state, req, ready] of [
    [s, action, true],
    [wait, { ...action, id: "q" }, true],
    [wait, { ...action, epoch: 2 }, true],
    [wait, action, false],
    [{ ...wait, pending: { id: "p", approved: true } }, action, true],
  ])
    a.throws(() => guard(state, req, ready));
});
test("privileged commands and arbitrary fields never cross renderer bridge", () => {
  for (const op of [
    "monitor",
    "physical_input",
    "status",
    "shell",
    "__proto__",
  ])
    a.throws(() => guard(s, { op, epoch: 3 }, true));
  a.throws(() => guard(s, { op: "stop", url: "file:///xx" }, true));
  a.deepEqual(guard(null, { op: "stop" }, false), { op: "stop" });
  a.deepEqual(guard(null, { op: "take_control" }, false), {
    op: "take_control",
  });
});
test("missing or ambiguous ownership never authorizes a desktop release", () => {
  const state = { ...s, phase: "PAUSED" };
  for (const epoch of [undefined, null, -1, 1.5])
    a.throws(() =>
      guard({ ...state, epoch }, { op: "hand_back", epoch }, true),
    );
  a.throws(() =>
    guard(
      { ...state, arm_requested: true },
      { op: "hand_back", epoch: 3 },
      true,
    ),
  );
});
test("shortcut and physical input can never race into handback", () => {
  for (const phase of [
    "AGENT_DRIVING",
    "WAITING_FOR_USER",
    "USER_DRIVING",
    "PAUSED",
    "DONE",
  ])
    for (const pending of [
      null,
      { id: "p", approved: false },
      { id: "p", approved: true },
    ])
      a.equal(
        shortcut({ phase, pending }),
        "take_control",
      );
  a.equal(shortcut(null), "take_control");
});
