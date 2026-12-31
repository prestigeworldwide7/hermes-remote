const { test } = require("node:test"),
  a = require("node:assert/strict");
const {
  windowOptions,
  allowSender,
  pointFor,
  passThrough,
} = require("../app/windows.cjs");
const { snapshot } = require("../app/wire.cjs");
test("overlays cannot receive focus, all renderers use isolated sandboxed local preloads", () => {
  for (const role of ["pill", "overlay"]) {
    const opts = windowOptions(
      role,
      { x: 0, y: 20, width: 600, height: 90 },
      true,
    );
    a.equal(opts.show, false);
    a.equal(opts.webPreferences.sandbox, true);
    a.equal(opts.webPreferences.contextIsolation, true);
    a.equal(opts.webPreferences.nodeIntegration, false);
    a.equal(opts.webPreferences.offscreen, true);
    if (role === "overlay") a.equal(opts.focusable, false);
  }
});
test("ACL checks known window, top-level frame and exact URL", () => {
  const frame = { url: "file:///pill.html" },
    sender = { mainFrame: frame };
  const ev = { sender, senderFrame: frame };
  a.ok(allowSender(ev, sender, frame.url));
  a.equal(
    allowSender({ ...ev, senderFrame: { ...frame } }, sender, frame.url),
    false,
  );
  a.equal(allowSender(ev, {}, frame.url), false);
  a.equal(allowSender(ev, sender, "file:///else.html"), false);
});
test("pointer is restricted to the primary display and disappears on disconnect or private takeover", () => {
  const point = { x: 0.3, y: 0.4, stage: "click", seq: 1 },
    s = { phase: "AGENT_DRIVING", pointer: point };
  a.equal(pointFor(s, 2, 2), point);
  a.equal(pointFor(s, 3, 2), null);
  a.equal(pointFor({ ...s, phase: "USER_DRIVING" }, 2, 2), null);
  a.equal(pointFor(null, 2, 2), null);
});
test("the bar yields pointer input only while the coordinator says the phone is driving", () => {
  const s = { phase: "USER_DRIVING", epoch: 3 };
  a.equal(passThrough({ state: { ...s, phone: true }, healthy: true }), true);
  a.equal(passThrough({ state: { ...s, phone: true }, healthy: false }), true);
  a.equal(passThrough({ state: { ...s, phone: false }, healthy: true }), false);
  a.equal(passThrough({ state: s, healthy: true }), false);
  a.equal(passThrough({ state: { ...s, phone: "yes" }, healthy: true }), false);
  a.equal(passThrough({ state: null, healthy: false }), false);
  a.equal(passThrough(undefined), false);
});
test("the phone flag crosses the wire as a strict boolean, and an older coordinator may omit it", () => {
  const base = {
    phase: "USER_DRIVING",
    epoch: 3,
    step: "",
    checking: false,
    summary: "",
    pending: null,
    handoff: null,
    pointer: null,
  };
  a.equal(snapshot({ ...base, phone: true }).phone, true);
  a.equal(snapshot({ ...base, phone: false }).phone, false);
  a.equal("phone" in snapshot(base), false);
  a.throws(() => snapshot({ ...base, phone: 1 }));
  a.throws(() => snapshot({ ...base, phone: "true" }));
});
