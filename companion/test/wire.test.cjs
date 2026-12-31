const { test } = require("node:test");
const a = require("node:assert/strict");
const fs = require("node:fs/promises");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { call, snapshot } = require("../app/wire.cjs");
const base = {
  phase: "USER_DRIVING",
  epoch: 1,
  step: "Checking the draft",
  checking: false,
  summary: "",
  pending: null,
  handoff: null,
  pointer: null,
};
test("private socket exchanges one bounded NDJSON frame; only projected state leaves main", async () => {
  const dir = await fs.mkdtemp(path.join(process.cwd(), ".sock-"));
  const sock = path.join(dir, "s");
  let msg;
  const server = net.createServer((c) =>
    c.once("data", (buf) => {
      msg = buf.toString();
      c.end(
        JSON.stringify({ ok: true, state: { ...base, extra: "private" } }) +
          "\n",
      );
    }),
  );
  try {
    await new Promise((r) => server.listen(sock, r));
    await fs.chmod(sock, 0o600);
    a.deepEqual(await call(sock, { op: "status" }), base);
    a.equal(msg, '{"op":"status"}\n');
    await fs.chmod(sock, 0o666);
    await a.rejects(call(sock, { op: "status" }));
  } finally {
    server.close();
    await fs.rm(dir, { recursive: true, force: true });
  }
});
test("show actual operation in addition to the model label", () => {
  a.equal(
    snapshot({
      ...base,
      pending: {
        id: "p",
        approved: false,
        label: "Do something",
        action: { kind: "type", text: "Sample draft" },
      },
    }).pending.detail,
    "Type text: “Sample draft”",
  );
});
test("malformed snapshots cannot release ownership or move an overlay", () => {
  for (const bad of [
    { phase: "UNKNOWN" },
    { epoch: -1 },
    { pending: { id: "", label: "action", approved: false } },
    { pointer: { x: 2, y: 0.5, seq: 1, stage: "click" } },
  ])
    a.throws(() => snapshot({ ...base, ...bad }));
});
