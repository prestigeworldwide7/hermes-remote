const { test } = require("node:test"),
  a = require("node:assert/strict"),
  { spawn } = require("node:child_process"),
  path = require("node:path");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
test("real disarmed native helper makes command-loop progress; suspended helper fails challenge without HID sampling", async () => {
  const { progress } = require("../build-native/progress.node"),
    child = spawn(path.resolve("../native/build/input-monitor"), [], {
      stdio: ["pipe", "pipe", "ignore"],
    });
  let output = "";
  child.stdout.on("data", (buf) => (output += buf));
  const exit = new Promise((r) => child.once("exit", r));
  try {
    await new Promise((r, j) => {
      child.once("spawn", r);
      child.once("error", j);
    });
    await sleep(100);
    const before = progress(child.pid);
    a.ok(Number.isSafeInteger(before));
    child.stdin.write("DISARM\n");
    await sleep(100);
    a.ok(progress(child.pid) > before);
    child.kill("SIGSTOP");
    await sleep(100);
    const stalled = progress(child.pid);
    child.stdin.write("DISARM\n");
    await sleep(100);
    a.equal(progress(child.pid), stalled);
    a.equal(output, "");
  } finally {
    child.kill("SIGCONT");
    child.stdin.end();
    await exit;
  }
});
