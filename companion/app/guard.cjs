"use strict";
const stopOps = new Set(["stop", "take_control", "pause"]);
const plan = (s) => (s?.phase === "AGENT_DRIVING" ? "ARM" : "DISARM");
// HID reports a content-free INPUT on a different pipe; no event identity or
// delivery order ties that edge to Electron's accelerator. Never toggle here.
const shortcut = () => "take_control";
function guard(s, q, healthy) {
  const fail = () => {
    throw Error("Control changed; review the latest state");
  };
  if (!q || typeof q !== "object" || Array.isArray(q)) fail();
  const fields = [
    "op",
    ...(stopOps.has(q.op) ? [] : ["epoch"]),
    ...(["approve", "deny"].includes(q.op)
      ? ["id"]
      : q.op === "set_task"
        ? ["task"]
        : []),
  ];
  if (Object.keys(q).some((k) => !fields.includes(k))) fail();
  if (stopOps.has(q.op)) return { op: q.op };
  if (
    !s ||
    !Number.isSafeInteger(q.epoch) ||
    q.epoch < 0 ||
    q.epoch !== s.epoch
  )
    fail();
  if (
    q.op === "hand_back" &&
    healthy &&
    !s.arm_requested &&
    !s.pending &&
    ["USER_DRIVING", "WAITING_FOR_USER", "PAUSED"].includes(s.phase)
  )
    return { op: q.op };
  if (
    ["approve", "deny"].includes(q.op) &&
    s.pending &&
    !s.pending.approved &&
    s.pending.id === q.id &&
    (q.op === "deny" || (healthy && s.phase === "WAITING_FOR_USER"))
  )
    return { op: q.op, id: q.id };
  if (
    q.op === "set_task" &&
    ["USER_DRIVING", "WAITING_FOR_USER", "PAUSED", "DONE"].includes(s.phase) &&
    !s.pending &&
    typeof q.task === "string" &&
    q.task.trim() &&
    q.task.length <= 1000
  )
    return { op: q.op, task: q.task.trim() };
  return fail();
}
module.exports = { guard, plan, shortcut };
