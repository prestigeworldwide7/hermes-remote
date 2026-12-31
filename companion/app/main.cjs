"use strict";
const {
  app,
  BrowserWindow,
  ipcMain,
  globalShortcut,
  Notification,
  screen,
  session,
  powerMonitor,
  protocol,
} = require("electron");
const path = require("node:path"),
  os = require("node:os"),
  fs = require("node:fs"),
  { spawn } = require("node:child_process");
const { call } = require("./wire.cjs"),
  { Controller } = require("./controller.cjs"),
  { MonitorLink } = require("./link.cjs"),
  {
    windowOptions,
    pointFor,
    allowSender,
    passThrough,
  } = require("./windows.cjs");
const argv = process.argv.slice(app.isPackaged ? 1 : 2);
if (argv.some((a) => a !== "--smoke-test" && !/^-psn_[0-9]+_[0-9]+$/.test(a)))
  process.exit(2);
const smoke = argv.includes("--smoke-test");
const { shortcut } = require("./guard.cjs");
const url = (role) => `hermes-ui://local/${role}.html`;
protocol.registerSchemesAsPrivileged([
  { scheme: "hermes-ui", privileges: { standard: true, secure: true } },
]);
const socket = path.join(
  os.homedir(),
  "Library/Application Support/Hermes Remote/control.sock",
);
const keys = "Command+Shift+Space";
// Fixture mode never acquires the OS shortcut, reads a real display, starts a helper, or contacts the server.
app.enableSandbox();
app.setActivationPolicy("accessory");
app.commandLine.appendSwitch("disable-background-networking");
if (smoke) {
  app.disableHardwareAcceleration();
  app.setPath("userData", fs.mkdtempSync(path.join(process.cwd(), ".smoke-")));
} else {
  const data = path.join(app.getPath("appData"), "Hermes Remote Companion");
  fs.mkdirSync(data, { recursive: true, mode: 0o700 });
  app.setPath("userData", data);
}
let bar,
  ghosts = new Map(),
  link,
  child,
  ctl,
  healthyKey = false,
  quitting = false,
  notice,
  notified = "",
  lastView = { state: null, healthy: false },
  timer,
  retryAt = 0,
  readyUI = false,
  yielding = false;
const fixtureScreen = {
  id: 1,
  bounds: { x: 0, y: 0, width: 1200, height: 800 },
  workArea: { x: 0, y: 24, width: 1200, height: 776 },
};
const primary = () => (smoke ? fixtureScreen : screen.getPrimaryDisplay());
const displays = () => (smoke ? [fixtureScreen] : screen.getAllDisplays());
function send(win, channel, data) {
  if (win && !win.isDestroyed() && !win.webContents.isDestroyed())
    win.webContents.send(channel, data);
}
// Pointer input passes through the bar, and it cannot hold keyboard focus, for
// as long as the phone is driving. See passThrough.
function yieldToPhone(on) {
  if (on === yielding || !bar || bar.isDestroyed()) return;
  yielding = on;
  bar.setIgnoreMouseEvents(on);
  bar.setFocusable(!on && !smoke);
  // A bar that already holds the keyboard would receive what the phone types.
  // Re-showing it inactive is the one way to make it give the keyboard up.
  if (on && !smoke && bar.isFocused()) {
    bar.hide();
    bar.showInactive();
  }
}
function publish(v) {
  lastView = v;
  yieldToPhone(passThrough(v));
  send(bar, "hr:state", v);
  for (const [id, g] of ghosts) {
    const p = v.healthy ? pointFor(v.state, id, primary().id) : null;
    const key = JSON.stringify(p);
    if (key !== g.key) {
      g.key = key;
      send(g.win, "hr:pointer", p);
    }
    if (!p && !smoke) g.win.hide();
    else if (p && !smoke && !g.win.isVisible()) g.win.showInactive();
  }
  if (
    !quitting &&
    !smoke &&
    v.state?.phase === "WAITING_FOR_USER" &&
    v.state.epoch !== notified
  ) {
    notified = v.state.epoch;
    try {
      notice = new Notification({
        title: "Hermes Remote",
        body: v.state.pending
          ? "Review one proposed action in the control bar."
          : "Your help is needed. See the handoff in the control bar.",
        silent: false,
        sound: "Tink",
      });
      notice.show();
    } catch {}
  }
}
function lock(win) {
  const wc = win.webContents;
  wc.setWindowOpenHandler(() => ({ action: "deny" }));
  for (const e of [
    "will-navigate",
    "will-frame-navigate",
    "will-attach-webview",
  ])
    wc.on(e, (e) => e.preventDefault());
  wc.on("render-process-gone", () => {
    if (!quitting) {
      readyUI = false;
      ctl?.revoke("loss");
    }
  });
  wc.on("unresponsive", () => {
    readyUI = false;
    ctl?.revoke("loss");
  });
  win.setContentProtection(true);
  if (!smoke)
    win.setVisibleOnAllWorkspaces(true, {
      visibleOnFullScreen: true,
      skipTransformProcessType: true,
    });
}
async function overlays() {
  const all = displays();
  for (const [id, g] of ghosts)
    if (!all.some((d) => d.id === id)) {
      g.win.destroy();
      ghosts.delete(id);
    }
  for (const d of all) {
    if (ghosts.has(d.id)) {
      ghosts.get(d.id).win.setBounds(d.bounds);
      continue;
    }
    const w = new BrowserWindow(windowOptions("overlay", d.bounds, smoke));
    lock(w);
    w.setIgnoreMouseEvents(true);
    w.setFocusable(false);
    if (!smoke) w.setAlwaysOnTop(true, "floating", 1);
    const g = { win: w, key: undefined, clickThrough: true };
    ghosts.set(d.id, g);
    await w.loadURL(url("overlay"));
    g.key = undefined;
  }
  publish(lastView);
}
async function windows() {
  const sessionUI = session.fromPartition("hermes-remote-ui");
  sessionUI.setPermissionRequestHandler((_wc, _p, cb) => cb(false));
  sessionUI.setPermissionCheckHandler(() => false);
  sessionUI.on("will-download", (e) => e.preventDefault());
  const files = new Map(
    ["pill", "overlay"].flatMap((r) =>
      ["html", "css", "js"].map((ext) => [
        `hermes-ui://local/${r}.${ext}`,
        [
          path.join(__dirname, "../build", r + "." + ext),
          { html: "text/html", css: "text/css", js: "text/javascript" }[ext],
        ],
      ]),
    ),
  );
  const allowed = new Set(files.keys());
  sessionUI.protocol.handle("hermes-ui", async (req) => {
    const file = files.get(req.url);
    if (!file || req.method !== "GET")
      return new Response(null, { status: 403 });
    return new Response(await fs.promises.readFile(file[0]), {
      headers: {
        "Content-Type": file[1] + "; charset=utf-8",
        "X-Content-Type-Options": "nosniff",
      },
    });
  });
  sessionUI.webRequest.onBeforeRequest((d, cb) =>
    cb({ cancel: !allowed.has(d.url) }),
  );
  const b = primary().workArea,
    width = Math.min(b.width, 570);
  bar = new BrowserWindow(
    windowOptions(
      "pill",
      {
        x: Math.round(b.x + (b.width - width) / 2),
        y: b.y + 7,
        width,
        height: 66,
      },
      smoke,
    ),
  );
  lock(bar);
  if (!smoke) bar.setAlwaysOnTop(true, "floating", 2);
  const acl = (e) => allowSender(e, bar?.webContents, url("pill"));
  ipcMain.handle("hr:initial", (e) =>
    acl(e) ? lastView : { state: null, healthy: false },
  );
  ipcMain.handle("hr:command", (e, q) =>
    !smoke && acl(e) && ctl ? ctl.action(q) : false,
  );
  ipcMain.on("hr:size", (e, h) => {
    if (acl(e) && Number.isInteger(h) && h >= 60 && h <= 440) {
      const [w, old] = bar.getSize();
      if (old !== h) bar.setSize(w, h, false);
    }
  });
  await Promise.all([bar.loadURL(url("pill")), overlays()]);
  if (!smoke) bar.showInactive();
  readyUI = true;
}
function processProgress() {
  return nativeBridge().progress;
}
function nativeBridge() {
  return require(
    app.isPackaged
      ? path.join(process.resourcesPath, "progress.node")
      : path.join(__dirname, "../build-native/progress.node"),
  );
}
function startHelper() {
  if (smoke || quitting || child || Date.now() < retryAt || !healthyKey) return;
  const exe = app.isPackaged
    ? path.join(process.resourcesPath, "input-monitor")
    : path.join(__dirname, "../../native/build/input-monitor");
  const proc = spawn(exe, [], {
    stdio: ["pipe", "pipe", "ignore"],
    env: { PATH: "/usr/bin:/bin" },
  });
  child = proc;
  let buffer = "";
  const local = new MonitorLink({
    progress: () => processProgress()(proc.pid),
    write: (s) => proc.stdin.write(s),
    edge: () => ctl.revoke("physical_input"),
    fault: () => {
      if (child !== proc) return;
      ctl.revoke("loss");
      proc.kill();
      child = null;
      retryAt = Date.now() + 2000;
    },
  });
  link = local;
  proc.stdin.on("error", () => local.lost());
  proc.on("error", () => local.lost());
  proc.on("exit", () => local.lost());
  proc.stdout.setEncoding("ascii");
  proc.stdout.on("data", (s) => {
    buffer += s;
    if (buffer.length > 1024) return local.lost();
    let i;
    while ((i = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, i);
      buffer = buffer.slice(i + 1);
      local.line(line);
    }
  });
  proc.once("spawn", () => {
    local.check();
    const t = setTimeout(() => {
      if (!local.healthy()) local.lost();
    }, 650);
    t.unref();
  });
}
function stop() {
  if (quitting) return;
  quitting = true;
  clearInterval(timer);
  if (!smoke) {
    globalShortcut.unregister(keys);
    child?.stdin.end();
    child?.kill();
    child = null;
  }
}
async function smokeTest() {
  const a = require("node:assert/strict"),
    g = ghosts.get(1);
  a.equal(typeof processProgress(), "function");
  a.equal(bar.isVisible(), false);
  a.equal(g.win.isVisible(), false);
  a.equal(g.win.isFocusable(), false);
  const auditWindows = nativeBridge().hiddenClickThroughCount;
  const installed = auditWindows();
  a.ok(installed >= 1);
  g.win.setIgnoreMouseEvents(false);
  a.equal(auditWindows(), installed - 1);
  g.win.setIgnoreMouseEvents(true);
  a.equal(auditWindows(), installed);
  for (const w of [bar, g.win]) {
    const prefs = w.webContents.getLastWebPreferences();
    a.equal(prefs.sandbox, true);
    a.equal(prefs.contextIsolation, true);
    a.equal(prefs.nodeIntegration, false);
    a.equal(
      await w.webContents.executeJavaScript("typeof require"),
      "undefined",
    );
  }
  const point = { x: 0.52, y: 0.26, stage: "preview", seq: 1 };
  publish({
    healthy: true,
    state: {
      phase: "WAITING_FOR_USER",
      epoch: 1,
      step: "Fixture review",
      checking: false,
      handoff: null,
      pending: { id: "one", approved: false, label: "Review fixture" },
      pointer: point,
    },
  });
  for (let i = 0; i < 45; i++) {
    if (
      (await g.win.webContents.executeJavaScript(
        '!!document.querySelector(".ghost")',
      )) &&
      (await bar.webContents.executeJavaScript(
        'document.body.innerText.includes("Review fixture")',
      ))
    )
      break;
    await new Promise((r) => setTimeout(r, 30));
  }
  a.ok(
    await bar.webContents.executeJavaScript(
      'document.body.innerText.includes("Review fixture")',
    ),
  );
  a.ok(
    await g.win.webContents.executeJavaScript(
      '!!document.querySelector(".ghost")',
    ),
  );
  a.equal(
    await g.win.webContents.executeJavaScript("typeof window.hr"),
    "undefined",
  );
  a.equal(
    await bar.webContents.executeJavaScript('window.hr.command({op:"stop"})'),
    false,
  );
  publish({ healthy: false, state: null });
  await new Promise((r) => setTimeout(r, 90));
  a.equal(
    await g.win.webContents.executeJavaScript(
      '!!document.querySelector(".ghost")',
    ),
    false,
  );
  console.log(
    "PACKAGED_SMOKE_OK: two hidden windows; sandbox; read-only fixture; primary ghost; disconnect clears overlay.",
  );
}
app
  .whenReady()
  .then(async () => {
    if (!smoke && !app.requestSingleInstanceLock()) return app.quit();
    await windows();
    if (smoke) {
      try {
        await smokeTest();
        app.exit(0);
      } catch (e) {
        console.error(e);
        app.exit(1);
      }
      return;
    }
    ctl = new Controller({
      rpc: (q) => call(socket, q),
      link: () => (healthyKey ? link : null),
      publish,
    });
    healthyKey = globalShortcut.register(keys, () => {
      const op = shortcut(ctl.state);
      if (op) ctl.action({ op });
    });
    for (const ev of [
      "display-added",
      "display-removed",
      "display-metrics-changed",
    ])
      screen.on(ev, () =>
        overlays().catch(() => {
          readyUI = false;
          ctl.revoke("loss");
        }),
      );
    powerMonitor.on("suspend", () => ctl.revoke("loss"));
    powerMonitor.on("lock-screen", () => ctl.revoke("loss"));
    function tick() {
      if (!readyUI) return;
      startHelper();
      link?.check();
      ctl.poll();
    }
    tick();
    timer = setInterval(tick, 200);
    app.on("second-instance", () => bar.showInactive());
  })
  .catch(() => app.exit(1));
app.on("window-all-closed", () => app.quit());
app.on("before-quit", (e) => {
  if (!smoke && ctl && !quitting) {
    e.preventDefault();
    clearInterval(timer);
    readyUI = false;
    ctl.revoke("loss").finally(() => {
      stop();
      app.exit(0);
    });
  } else stop();
});
app.on("will-quit", stop);
