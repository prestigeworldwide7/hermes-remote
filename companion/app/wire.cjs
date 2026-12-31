"use strict";
const net = require("node:net"),
  fs = require("node:fs/promises"),
  path = require("node:path");
class StaleEpoch extends Error {}
function must(condition) {
  if (!condition) throw Error("Invalid control data");
}
const text = (s, limit = 8192) => {
  must(typeof s === "string" && s.length <= limit);
  return s;
};
const num = (n) => {
  must(Number.isSafeInteger(n) && n >= 0);
  return n;
};
const bool = (v) => {
  must(typeof v === "boolean");
  return v;
};
function snapshot(s) {
  must(
    s &&
      [
        "AGENT_DRIVING",
        "USER_DRIVING",
        "WAITING_FOR_USER",
        "PAUSED",
        "DONE",
      ].includes(s.phase),
  );
  const out = {
    phase: s.phase,
    epoch: num(s.epoch),
    step: text(s.step),
    checking: bool(s.checking),
    summary: text(s.summary),
    pending: null,
    handoff: null,
    pointer: null,
  };
  if (s.monitor_healthy !== undefined)
    out.monitor_healthy = bool(s.monitor_healthy);
  if (s.arm_requested !== undefined) out.arm_requested = bool(s.arm_requested);
  if (s.phone !== undefined) out.phone = bool(s.phone);
  if (s.pending !== null) {
    const p = s.pending;
    must(p && p.id);
    out.pending = {
      id: text(p.id, 256),
      label: text(p.label),
      approved: bool(p.approved),
    };
    if (p.action) {
      const a = p.action;
      let detail;
      if (a.kind === "type") detail = `Type text: “${text(a.text, 2000)}”`;
      else if (a.kind === "key") detail = `Press key: ${text(a.key, 48)}`;
      else {
        must(
          a.kind === "click" &&
            [a.x, a.y].every((n) => Number.isFinite(n) && n >= 0 && n <= 1),
        );
        detail = `Click primary display: x ${a.x}, y ${a.y} (normalized)`;
      }
      out.pending.detail = detail;
    }
  }
  if (s.handoff !== null) {
    const h = s.handoff;
    out.handoff = {
      reason: text(h.reason),
      user_instruction: text(h.user_instruction),
      resume_plan: text(h.resume_plan),
    };
  }
  if (s.pointer !== null) {
    const p = s.pointer;
    must(
      p &&
        [p.x, p.y].every((n) => Number.isFinite(n) && n >= 0 && n <= 1) &&
        ["click", "preview"].includes(p.stage),
    );
    out.pointer = { x: p.x, y: p.y, stage: p.stage, seq: num(p.seq) };
  }
  return out;
}
async function call(socket, request) {
  for (const [file, isDir] of [
    [path.dirname(socket), true],
    [socket, false],
  ]) {
    const st = await fs.lstat(file);
    must(
      st.uid === process.getuid() &&
        !(st.mode & 0o077) &&
        (isDir ? st.isDirectory() : st.isSocket()),
    );
  }
  return new Promise((resolve, reject) => {
    const c = net.createConnection(socket);
    let size = 0,
      parts = [];
    const timer = setTimeout(() => finish(Error("Coordinator timed out")), 750);
    let done = false;
    function finish(err, s) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      c.destroy();
      if (err) reject(err);
      else resolve(s);
    }
    c.on("error", finish);
    c.once("connect", () => c.write(JSON.stringify(request) + "\n"));
    c.on("data", (chunk) => {
      size += chunk.length;
      if (size > 65536) return finish(Error("Control frame too large"));
      parts.push(chunk);
      const i = chunk.indexOf(10);
      if (i < 0) return;
      try {
        const r = JSON.parse(Buffer.concat(parts).toString("utf8"));
        if (r.ok === false && r.error === "stale ownership epoch")
          throw new StaleEpoch();
        must(r.ok === true);
        finish(null, snapshot(r.state));
      } catch (e) {
        finish(e);
      }
    });
    c.on("close", () => finish(Error("Coordinator disconnected")));
  });
}
module.exports = { call, snapshot, StaleEpoch };
