"use strict";
const path = require("node:path");
function windowOptions(role, bounds, fixture = false) {
  const overlay = role === "overlay";
  return {
    ...bounds,
    type: "panel",
    frame: false,
    transparent: true,
    backgroundColor: "#00000000",
    hasShadow: false,
    show: false,
    focusable: !overlay && !fixture,
    resizable: false,
    movable: !overlay,
    fullscreenable: false,
    maximizable: false,
    minimizable: false,
    alwaysOnTop: !fixture,
    skipTaskbar: true,
    acceptFirstMouse: true,
    roundedCorners: false,
    webPreferences: {
      preload: path.join(__dirname, `${role}-preload.cjs`),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      webSecurity: true,
      devTools: false,
      webviewTag: false,
      backgroundThrottling: false,
      offscreen: fixture,
      partition: "hermes-remote-ui",
    },
  };
}
function allowSender(ev, wc, url) {
  return (
    !!wc &&
    ev.sender === wc &&
    ev.senderFrame === wc.mainFrame &&
    ev.senderFrame?.url === url
  );
}
function pointFor(s, display, primary) {
  if (
    display !== primary ||
    !s ||
    !(
      s.phase === "AGENT_DRIVING" ||
      (s.phase === "WAITING_FOR_USER" && s.pending && !s.pending.approved)
    )
  )
    return null;
  return s.pointer || null;
}
// While the owner drives from the phone, its taps arrive as real pointer input on
// this Mac, and the bar is hidden from the phone's view of the screen. The bar
// must not take them: it would swallow a tap on whatever the phone shows under
// it, or press one of its own buttons unseen. This follows the coordinator's
// state only: no region, source or timing is guessed, and a lost coordinator
// (no state) is never pass-through.
const passThrough = (v) => v?.state?.phone === true;
module.exports = { windowOptions, allowSender, pointFor, passThrough };
