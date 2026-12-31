# Hermes Remote

See and control your own Mac from your phone, from inside a Hermes chat.

Send `/remote` in Hermes Mobile or in your private Telegram bot chat, tap the
one-use link, and the Mac's screen opens in the in-app browser: tap to click,
pinch to zoom, type on the phone keyboard, hold ⌘ or ⇧ to select several items.
When an agent is working on the Mac, the same panel is how it hands you the
desktop for the one step it cannot do (a password, a passkey, a CAPTCHA) and
takes it back when you are done.

<img src="docs/phone-control-preview.png" alt="The phone panel with a synthetic desktop" width="260">

This is a personal project, published so you can build your own version. It was
written for one Mac and one owner. Read [SECURITY.md](SECURITY.md) before you
run it: the link it issues is full control of your computer.

## How it fits together

| Part | What it does |
|---|---|
| `server.py`, `index.html`, `open.html` | The panel. A loopback-only HTTP server that serves frames and forwards input through [cua-driver](https://github.com/trycua/cua). |
| `start.py`, `stop.py`, `lifecycle.py`, `hermes-remote` | Session lifecycle. Starts the panel, publishes it to your tailnet with a foreground `tailscale serve` on port 8443, and removes the route when the session ends. |
| `scripts/remote_telegram/` | The Hermes gateway plugin that adds `/remote`. It verifies who is asking, starts the panel, and issues a one-use invitation valid for 90 seconds. |
| `handoff.py`, `supervisor.py`, `agent_lease.py`, `consent.py` | Who owns the desktop (agent or human), handoff and handback, and refusing macOS permission prompts from the phone. |
| `companion/`, `native/`, `local_vision/` | Optional. A Mac status bar that shows who is driving, a physical-input monitor, and a local vision worker. |

Nothing is reachable from the public internet. The panel binds to loopback,
Tailscale Serve terminates TLS on the Mac, and there is no Funnel and no public
fallback.

## Requirements

- An Apple-silicon Mac. Developed on macOS 27 with the system Python 3.9.
- [CuaDriver](https://github.com/trycua/cua) at `/Applications/CuaDriver.app`,
  with Accessibility and Screen Recording granted. The argument contract in
  `tests/test_driver_contract.py` was recorded from cua-driver 0.52.0.
- [Tailscale](https://tailscale.com) on the Mac and the phone, same account,
  with MagicDNS and HTTPS certificates enabled for the tailnet. The CLI is
  expected at `/Applications/Tailscale.app/Contents/MacOS/Tailscale`.
- Hermes Agent with the gateway running under the default profile.
- For Telegram: the gateway's own `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HOME_CHANNEL`
  and `TELEGRAM_ALLOWED_USERS`. The plugin reads them from the gateway and
  stores nothing itself. `/remote` only answers the home chat when that chat
  is also on the allowlist.
- For Hermes Mobile: the gateway published to your tailnet with Tailscale
  Serve on HTTPS 443 → `http://127.0.0.1:9120`, Funnel off, and an iOS device
  that is online in the same Tailscale account. Other devices are refused.

## Install

The project path is fixed: the plugin and `stop.py` both expect
`~/Projects/desktop-remote`.

```sh
git clone https://github.com/prestigeworldwide7/hermes-remote.git ~/Projects/desktop-remote
cd ~/Projects/desktop-remote
mkdir -p ~/.local/bin && ln -s "$PWD/hermes-remote" ~/.local/bin/hermes-remote

# Check the panel by itself first, on this Mac only.
hermes-remote start --no-tunnel
hermes-remote status
hermes-remote stop

# Install the gateway plugin.
mkdir -p ~/.hermes/plugins/remote-telegram
install -m 600 scripts/remote_telegram/__init__.py scripts/remote_telegram/plugin.yaml \
  ~/.hermes/plugins/remote-telegram/
hermes --profile default plugins enable remote-telegram --no-allow-tool-override
hermes --profile default plugins doctor remote-telegram
```

Then send `/remote` from a new local chat in Hermes Mobile, or from your
private Telegram chat with the bot. [scripts/remote_telegram/README.md](scripts/remote_telegram/README.md)
covers activation and what the plugin checks before it answers.

## What to expect

- It follows Hermes internals. The Mobile route wraps the gateway's command
  dispatcher and delivers the link as a chat message on the requesting socket.
  Neither is a public plugin interface, so a Hermes upgrade can break it.
  Re-run the test suite and send a real `/remote` after every upgrade.
- It is a still-frame feed, about two frames a second, not video.
- It has had no outside security review.
- Credentials never belong in this repository. `token.txt`, `state.json` and
  the logs are created at run time, are owner-only, and are in `.gitignore`.
  `scripts/pre_commit_guard.py`, installed as a pre-commit hook, refuses a
  commit that contains one.

## Tests

```sh
PYTHONPATH=. uv run --with pytest --with playwright --with pillow \
  python -m pytest -q tests test_input_ownership.py
node --test test_frame_gestures.cjs
```

The suites use fixtures only. They never start a real session, mint an
invitation or send a message.

## License

[MIT](LICENSE).

---

## Quick reference

- **Hermes Mobile:** Connect via the Tailscale gateway address, sign in, open a new local chat and send `/remote`. Open the private link within 90 seconds. Use `/remote status`, `/remote watch`, or `/remote stop` from the same app. A mirrored Telegram conversation is not a writable local session. Do not share or forward links.
- **Telegram:** Send the same commands in the owner’s private bot chat or topic. The native Telegram update remains mandatory there.
- Mobile requires an authenticated default-profile gateway operator session with control rights and the Mac owner’s online iOS peer through private Serve on 443. Mobile is independent of Telegram. No model command, client label or chat text can authenticate a request. Recheck both admission paths after upgrading Hermes: the plugin scopes gateway `execute_command` without changing its decisions.


Hermes Remote gives the owner of this Mac a live view and deliberate control from a phone. It is not a hosted cloud computer and does not keep a sleeping or offline Mac reachable.

## Use it

- `/remote watch` preserves current ownership instead of interrupting an agent. It is a full-control invitation, not a read-only credential. Tap Take control when needed. Redemption replaces the previous browser.
- `/remote status` checks tailnet reachability before reporting live. `/remote stop` ends the session. A fresh `/remote` checks an existing route and can repair a lost connector without resetting the Mac-side handoff. A replacement hostname requires a fresh button; an old tab cannot follow a hostname change.

- Send **`/remote`** as a new message in your private chat with the bot. Open the private link promptly. If the link has expired, was already opened in another browser, or the current browser lost its cookie, send `/remote` again. Do not forward the link.
- The panel says who controls the desktop. **Take control** to drive: tap to click, pinch to zoom, drag to move around, swipe to scroll, touch and hold to right-click. To select several items, tap **⌘** (add one at a time) or **⇧** (extend a range) above the dock, tap the items, then tap the key again to release it; a held key also rides on a drag and lets go by itself after 30 quiet seconds. Tap a field before entering sensitive text, and check the target on the Mac. Phone-side masking does not make an ordinary destination field secret. Never send credentials in Telegram messages.
- **Return control** hands the desktop back to the waiting agent; the view stays open. **End session** (the × at the top left, tapped twice) terminates viewing and control. Closing a tab is not the same as ending the session. macOS system permission decisions must be made directly on the Mac.
- A handback releases a waiting task. It does not create a new agent turn or resurrect an expired task; if the agent is no longer waiting, say **continue** in the original conversation.

## The Mac companion

In a **new supervised session**, a floating bar shows who owns the Mac. In the bar, use **Set task**, describe one non-sensitive task, then choose **Done, hand back**. This starts the local `desktop-vision` model only when needed. `⌘⇧Space` takes control; it never releases control or approves a proposal. Use the separate handback button to resume. A registered hotkey and healthy input monitor are prerequisites. **Stop** ends the task, not remote access. **New task** starts in Paused; **End session** on the phone disconnects remote access.

The worker must take a new privacy-checked frame and re-plan on handback. It requests a human click when it cannot bind the target to that frame; the production adapter does not send agent clicks. A detected credential field withholds the entire frame, even if it is not focused. No accessibility check can recognize every secret drawn inside an image. Do not demonstrate this with a password.

**While your phone has control the bar steps aside.** The bar floats above every window and is hidden from screen capture, so the phone never sees it, yet a phone tap is real pointer input on the Mac. Under the bar (the top centre of the screen: Chrome's tabs and address bar) a tap used to be swallowed, or could press a bar button unseen. So while a phone is attached and may send input, the bar reads **Your phone has control**, shows no controls, lets every click through and cannot hold the keyboard. Hand back from the phone. About 20 seconds after the phone stops watching (tab closed or put away), or as soon as control is returned, the bar takes clicks on the Mac again.

The [Mac companion guide](companion/README.md) covers the build and UI; [owner acceptance](docs/owner-acceptance.md) covers a harmless real-device test. Installing an updated app does not upgrade a running server. End the earlier session and send a fresh `/remote` before testing the companion.

## What goes where

The gateway verifies the incoming Telegram command and destination. The local server issues one random invitation, valid for at most 90 seconds. Telegram receives the full invitation link. Its fragment is removed from the browser address before the browser submits it in a same-origin HTTPS request. A successful exchange issues an HttpOnly, SameSite=Strict session cookie (Secure at the edge), invalidates the invitation and unpairs the previous browser. A new unused invitation supersedes an older unused one. The master credential is local; legacy public `?t=` links do not work on the replacement. No login secrets go through Telegram by design. **This is not end-to-end encryption between the phone and Mac**: Tailscale Serve terminates TLS locally on the Mac. The first bearer to redeem an invitation wins. A compromised Telegram account or host is outside this boundary.

The agent's panel API cannot capture screen/field details, send input, or reclaim the desktop while the human holds it. That is a panel boundary, **not** a sandbox for other processes running as your macOS user. Other screen-recording tools, a destination app, or a person at the physical Mac can see what is displayed. Do not run other desktop automation during private takeover.

## Operations

- `hermes-remote start`, `hermes-remote status`, `hermes-remote stop`, `hermes-remote rotate` manage the session. Rotation revokes existing browser access. The gateway is the remote invitation issuer; never send a URL copied from state, logs, or terminal output.
- `hermes-remote ask "Complete the sign-in on the Mac"` sets a specific handoff prompt. Tell the owner in the originating private Telegram conversation to send `/remote`. `hermes-remote wait --timeout 300` observes the handback. Only continue after a successful return. Do not infer success from a timeout or unreachable server.
- Use Tailscale on both devices. The loopback-only panel uses temporary private HTTPS Serve on 8443 with no public fallback. See `TAILSCALE-NOTES.md`.
- Gateway installation and activation: see `scripts/remote_telegram/README.md`.

### Connection failures

`/remote` sends the button only after a verified HTTPS connection, a bare JSON 401 at `/`, a byte-exact `/open`, and a rechecked local authority. A registered connector is insufficient. `hermes-remote status` checks recorded identities, loopback ownership and, for a tailnet session, the landing page; it returns nonzero if unverified. `doctor` is about the local companion, not private routing.

| Result | Meaning and action |
|---|---|
| R5-DNS / R5-HTTPS / R5-TIMEOUT | Name resolution, tailnet connectivity or deadline failed. Check connectivity; if normal, check Tailscale on both devices. |
| R5-TLS / R5-ROUTE | Certificate or private routing could not be verified. Never click through security warnings or substitute an IP. |
| R5-CONNECTOR / R5-LOCAL / R5-STATE / R5-SAFETY | Check `/remote status` and the owner-only diagnostics. Use `/remote stop` to retire a known session. Never delete the lock, token or PID records to force a restart. |
| R5-BUSY | A delivery is already in progress. Wait for its result. |


## Developer checks

Run from the project root: `PYTHONPATH=. uv run --with pytest --with playwright --with pillow python -m pytest -q tests test_input_ownership.py` and `node --test test_frame_gestures.cjs`. Use disposable fixtures, never real credentials or permission approvals. Do not run tests against the active state file or send live takeover links as test messages.

## Hard-won constraints (cua-driver 0.52.0)

### Front-end: a `fetch` chain that does not `return` kills the whole script

`fetchFrame()` originally ended with `fetch(...).then(...).then(...).catch(...)`
and no `return`. `requestFrame()` then called `fetchFrame().then(...)`, which
threw `TypeError: Cannot read properties of undefined (reading 'then')` on the
**first frame** — inside `startPolling()`, before any gesture handler was
registered. The script died silently partway through: the frame feed kept
running, but no zoom button, no pinch, no click handler was ever attached.

This is invisible to a casual look because the page renders fine and frames
keep arriving. Two lessons:

1. **A promise chain must be `return`ed.** If a function starts a chain and
   the caller wants to chain onto it, `return` it.
2. **A failed script load leaves a half-attached UI.** Trap load-time errors
   with `Page.addScriptToEvaluateOnNewDocument` before the page script runs —
   installing an `error` listener after load is too late to catch a top-level
   throw, and `window.onerror` only catches what fires after it is installed.

Also: `requestFrame()` sets `frameBusy = true` before the call. If the call
throws, `frameBusy` stays `true` forever and no frame is ever requested
again. It now wraps the call in `try/catch` and clears the flag on failure.


These cost real debugging time. Do not "simplify" them away.

1. **Every call needs the same `session` label.** The driver tracks a capture
   generation per session. A capture from session A cannot be clicked by a
   call in session B — it fails with `capture_generation_mismatch`. The server
   sets `session` on *every* driver call.
2. **Pixel coordinates must carry `capture_id`.** With `capture_id`, x/y are
   read in that capture's own pixel space (1:1 with the served frame).
   Without it, x/y are read as *native* display pixels and divided by the
   scale factor — landing at half the intended point on a Retina display.
   The browser therefore sends `capture_id` with every pixel action.
3. **`capture_id` goes stale.** The driver retires old captures. A click can
   arrive with an id the driver no longer knows -> `capture_not_found` or
   `capture_generation_mismatch`. The server retries once against a fresh
   capture; frame geometry is unchanged, so the coordinates still address the
   same screen location.
4. **Background delivery is refused while the screen is locked**
   (`code: screen_locked`). `delivery_mode: foreground` is the default
   everywhere in this panel — deliberate remote control is the point.
5. **The login window is a normal window, not a special case.** It is
   `loginwindow` pid 610, window 7917, and its AX tree exposes the password
   field as `AXTextField` / `id=UserPasswordTextField` once the
   "Enter Password" prompt is clicked.

### A window the phone cannot see can still take its taps

The driver's desktop click is real pointer input (`route: global_input`): it goes to
whatever window is on top at that point, including windows excluded from screen
capture. The companion's control bar is one: always on top, 570pt wide at the top
centre, and invisible in every frame the phone gets. Taps on Chrome tabs under it
returned 200 with `effect: unverifiable` and did nothing. A click reported as
delivered is not a click that reached its target. The coordinator now publishes
`phone` in its state and the companion ignores pointer input while it is true
(`tests/test_phone_driving_signal.py`, `companion/test/windows.test.cjs`). To see what
is really on top at a point, list the WindowServer's windows at every layer; the
driver's `list_windows` only reports layer 0.

### The driver refuses arguments it does not declare

Every input tool's schema is `additionalProperties: false`. One undeclared
field does not degrade a call, it fails it. Only `click` declares `capture_id`;
`scroll` and `drag` do not, and forwarding the phone's `capture_id` to them
made every scroll and drag come back "desktop input failed". The server now
builds each tool's arguments explicitly, and `tests/test_driver_contract.py`
checks every action the panel can send against the argument list recorded from
the driver's `tools/list`. Re-record that list when the driver is upgraded.

For `scroll` and `drag` the x,y are in the pixel space of the current desktop
capture, which is always the 1000px frame the phone is looking at.

When an input fails, the log names the kind of action and the exception class
(`{"kind": "input_failed", "action": "scroll", "error": "DriverError"}`) and
never the driver's message or anything typed.

## Zoom and the visible cursor

Two requests: magnify the desktop to click precisely, and see where you are
clicking. Zoom and pan happen on the phone, instantly; the Mac only supplies
pixels.

### How zoom works

The whole desktop is laid out once, in screen points, inside one element
(`#world`). Zooming and panning change a single CSS transform on it
(`translate3d` + `scale`), so the picture follows the fingers at the display's
refresh rate with no request to the Mac. Nothing about a pinch waits on the
network.

Two image layers share that element:

| Layer | Route | What it is |
|---|---|---|
| base | `/frame.jpg` | the whole screen from the driver, 1000px wide, with a `capture_id`. Always present, so there is something under the fingers at any zoom. |
| sharp | `/view.jpg` | a native-resolution crop of the part being looked at (plus a margin), laid over the base once the view comes to rest above 1.25×. |

The sharp layer is only an enhancement. If the crop fails — it uses
`screencapture`, which needs Screen Recording permission in the panel's
process chain — the zoomed view is softer, never broken: no banner, no lost
feed, and the crop is retried every 15s.

`cua-driver`'s `zoom` tool is **window-scoped only** — it requires a
`window_id` and cannot crop the desktop. So `viewport.py` makes the crop with
macOS primitives:

```
screencapture -x -t png           native capture
sips -c H W --cropOffset Y X      crop to the requested region
sips -s format jpeg -Z N          downscale and encode for the wire
```

So a 320x70 point region comes back as a sharp 1400px-wide image — genuine
native resolution, not an upscaled thumbnail.

### The frame feed

One request runs at a time and the next starts as soon as the last one is on
screen. Each request names the frame already shown (`have=<digest>`); an
unchanged screen is answered with an empty `204` that still carries a fresh
`capture_id` and pointer position, so a still desktop costs no image.

The rate is bounded by the driver: `get_desktop_state` takes ~340ms at 1000px
(PNG encoding), so the feed tops out near 2.5 frames a second. The all-black
"display asleep" check used to scan every frame in pure Python (~290ms); it
now runs only on frames small enough to be blank (a black PNG compresses to a
few KB, a real desktop to hundreds). Smooth video would need a native capture
helper that streams; this is a still-frame feed.

### How the cursor works

Every frame response carries the Mac's pointer position in screen points
(`X-Cursor-X` / `X-Cursor-Y`, from the driver's `get_cursor_position`, ~1ms).
The panel draws its own arrow at that point inside the transformed world, so
it moves with the picture during a pinch. It is drawn at the Mac's own scale
once zoomed in, with a floor so it can still be found at fit zoom (12px to
22px on the glass). Crops are requested with `cursor=0` so the pointer is
never drawn twice.

The driver's own `set_agent_cursor_enabled` does **not** render into desktop
captures — it only affects the agent cursor overlay, so it is not what draws
the pointer here.

### Coordinate spaces

| Space | Size | Used by |
|---|---|---|
| screen points | 1440 x 900 | what the user clicks; the panel's API |
| native pixels | 2880 x 1800 | the `screencapture` buffer (scale 2.0) |
| driver capture px | e.g. 1000 x 625 | the driver's `get_desktop_state` frame |

Everything on the wire is screen points. The browser asks for a region in
screen points; the server converts.

### Clicking while zoomed

A tap is converted from the glass to a screen point through the view
transform, then into the pixel space of the base frame, and sent as `click`
with that frame's `capture_id` — the one path verified 1:1. Because the base
frame is always present, this is the same at every zoom; the sharp crop is
never the click's frame of reference.

If the frame metadata is missing, the panel sends `click_at` with the screen
point instead. The driver's desktop-scope coordinate space is ambiguous
without a `capture_id` (it has been observed both to divide by the Retina
scale factor *and* to rescale by the last capture's dimensions), so
`click_at` takes a fresh driver capture, maps the screen point into that
capture's pixel space, and clicks with its `capture_id`.

Verified: clicking at screen points (400,300), (150,700), (1200,800) each
moved the real macOS pointer to within 1px of the target.

Note the driver **refuses** to click a system security/consent prompt
(`security_prompt_protected`) — that is the safety guard working, not a bug.

### The phone keyboard (why it did not appear, and what it does now)

**The problem.** The live view is an `<img>`. Tapping it focuses nothing in
the page, so iOS never raises the on-screen keyboard. The owner could click
the Mac's password field and have no way to type.

**The hard constraint.** iOS Safari ignores a programmatic `focus()` that
happens outside a user gesture — the element focuses but **no keyboard
appears** (WebKit bug 195884). Apple explicitly keeps this behaviour. So the
keyboard cannot be raised from a promise callback after an async check; it
must be raised **synchronously inside the tap handler**.

**The design that satisfies it.** The panel needs to know, *at the moment of
the tap*, whether the tap landed on a text field on the Mac. That knowledge
cannot come from a round trip in the gesture, so it comes from state the
phone already has:

1. `GET /fields` returns the screen-point rectangles of the Mac's text
   fields, plus whether one is focused. The panel fetches it the moment you
   take control and every 900ms while you hold it.
2. On a tap, the panel hit-tests the tap's screen point against those
   rectangles — **synchronously**, inside the `pointerup` handler.
3. If it hits a text field, the panel focuses its own carrier `<input>`
   right there, inside the gesture, and iOS raises the keyboard.
4. The click goes to the Mac at the same time.

The keyboard button in the bottom bar raises it too, for anything the
rectangles miss.

**Typing is live.** There is no draft box on the phone. The carrier is an
invisible `type="password"` input holding one zero-width character; each key
is read from it and sent straight to the Mac, in order, one request at a
time (`type_into_focused` with `secure: true`, or `key` for Return, Delete,
Tab, Esc and the arrows). The carrier is reset after every key, so nothing
typed is ever shown, stored or left behind on the phone, and iOS offers no
autocorrect or predictive bar for it. ⌘ ⌥ ⌃ ⇧ are sticky: tap one, then a
letter, and the pair goes as a shortcut. **Send text** (the clipboard icon)
opens a masked box for pasting a whole string at once.

Keys never overtake the tap that chose their target: typing waits for an
in-flight click, and after a click that failed, typing is refused until a
click succeeds.

**How the Mac's focused field is found.** `get_window_state` with
`since:"latest"` returns a `focused_element` string such as
`[4] AXTextField "UserPasswordTextField"`, which gives the role and whether
it is a password field. The AX frames are absolute screen points (verified:
the login window's password field reports x=653 y=803 w=133 h=18, matching
the rendered screenshot).

**The lock screen is a special case.** The macOS login window lives at
window layer 2004, and `list_windows` only reports layer-0 windows unless
asked by pid — the `app` filter does not match it either. The panel finds
its pid with `pgrep -x loginwindow` and queries it directly. Without this,
the password field on the login screen is invisible to the panel, which is
precisely the case that matters most.

**Verified:** tapping the Mac's password field raises the phone keyboard with
`type=password`; typing reaches the Mac's focused field (2 bullets
confirmed by reading the AX value back); the log records
`{"kind":"type","secure":true}` with no character count; a tap on a
non-field area does NOT raise the keyboard.

**Typing target.** `type_into_focused` types into whatever the Mac has
focused, without naming an element. The client cannot name a Mac element,
and letting it would allow aiming a secret at an arbitrary field, so the
action accepts only text.

### Gestures

| Gesture | Watching | In control |
|---|---|---|
| tap | says why nothing was sent | click (+ raises the phone keyboard if it hit a text field) |
| double-tap | zoom to 2.5× at that point / back to fit | double-click |
| touch and hold (0.5s) | — | right-click |
| touch and hold, then drag | — | drag on the Mac |
| **⌘ / ⇧ / ⌥ / ⌃, then tap** | — | click with that key held; stays held across taps until tapped again |
| **two-finger pinch** | **zoom, anchored under the fingers** | **zoom, anchored under the fingers** |
| **two-finger slide** | move the view | move the view |
| one-finger drag, zoomed in | move the view, with momentum | move the view, with momentum |
| one-finger swipe where the view cannot move | — | scroll the Mac (at fit, or against an edge) |
| mouse drag (desktop browser) | — | drag on the Mac |
| ⌘/ctrl + wheel, or `+` / `−` in the ⋯ sheet | zoom | zoom |
| wheel | move the view when zoomed | scroll the Mac |

Everything that only changes what you see is free in both states. Only taps,
holds, swipes-to-scroll and keys reach the Mac, and only while you have
control.

Pinch is implemented on Pointer Events, tracked per `pointerId`, so a
two-finger gesture is recognised as one gesture instead of two competing
drags.

**The pinch anchor.** The screen point under the midpoint of the fingers
stays under it while the fingers spread and travel, so one gesture zooms and
moves at once. A small dead zone (6% of the starting spread) keeps a
two-finger slide from changing the zoom by accident.

**Rubber band.** Pinching below fit or past 8×, or dragging past an edge,
stretches and then springs back, instead of stopping dead.

**Pinch never clicks.** Any gesture that used two or more fingers suppresses
the click path regardless of geometry. Tested: a pinch sends **0** actions to
the Mac; a tap sends exactly **1**.

**Pan or scroll.** A one-finger drag moves the view if the view can move in
that direction. If it cannot — at fit zoom, or already against that edge —
the same swipe scrolls the Mac under the finger instead, in wheel notches,
one request at a time. One notch moves a Mac page about 10pt (measured against
the real driver), so a notch is sent for every 10pt the finger travels at the
current scale and the page keeps pace with the finger at any zoom. A request
carries at most 30 notches, about a second of delivery; after the finger lifts
what is owed is sent once and the page does not trail on.

**Pointer capture.** `stage.setPointerCapture` keeps a finger tracked even
when it leaves the stage mid-gesture. A finger whose `pointerup` was lost
(iOS can drop one mid-pinch) is discarded when the next primary pointer
arrives, so a later tap is still a tap.

These are covered by `test_frame_gestures.cjs` (the real gesture code in a
stub stage) and `tests/test_phone_view.py` (Chromium with touch). Feel on a
real phone is a matter for the owner acceptance check, not a test.