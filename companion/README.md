# Hermes Remote · Mac companion

A local, draggable ownership indicator and handoff control for the existing Hermes Remote coordinator. It does not capture the desktop, drive applications, start the model worker, or need a model key. The only process it starts is the local input monitor.

**Controls.** Move the pill by its emblem or status. **Take control** or **⌘⇧Space** interrupts the agent; **Pause** parks it; **Stop** ends the task. **Done, hand back** is deliberately separate from the takeover target: a mouse movement that causes takeover cannot turn the button under your pointer into permission to resume. The shortcut only takes control: it never hands back or approves. Click or press Enter on **Done, hand back** to consent for the displayed ownership epoch. With an active task, the managed worker sends task text and privacy-checked screen images to `desktop-vision` on this Mac (`127.0.0.1`, a per-session port). No fixed port or externally configured endpoint is inferred by the bar. Review the actual action and press **Approve once** or **Deny** for each proposal. A human-owned or paused card can set a task; a release after a handoff or approval is not implicit consent for future inputs. A native notification requests attention without quoting task content; its Tink sound respects macOS notification preferences.

**Phone control.** The bar is hidden from screen capture, so a phone driving this Mac cannot see it, but the phone's taps are real pointer input. While the coordinator reports `phone: true` (a phone is attached and may send input) the bar shows **Your phone has control** with no controls, ignores pointer input so clicks reach the window underneath, and cannot become the key window. It follows that one state field: no region, input source or timing is guessed, and with no coordinator state it is never pass-through. Approval prompts are unaffected: the phone may not send input while one is pending.

**Build** (macOS arm64, Xcode command-line tools, Node 22.12+):

```sh
make -C ../native                  # shared native helper, prerequisite
npm ci --no-fund --no-audit
npm test                         # private fixture socket + disarmed child; no real input
npm run smoke                    # fresh headless synthetic page -> preview/handoff.png
npm run package                  # local ad-hoc signing; no Apple account
'out/Hermes Remote-darwin-arm64/Hermes Remote.app/Contents/MacOS/Hermes Remote' --smoke-test
```

Bundle: `out/Hermes Remote-darwin-arm64/Hermes Remote.app`; ID `com.hermes.remote.companion`. The parent launcher installs it as `~/Applications/Hermes Remote.app`. Use the installed binary for the real panel: the authority identifies the companion by its executable, not a renderer token. No installation, LaunchAgent, login item or live session is created by the build.

**Verification boundaries.** The packaged smoke makes two hidden, offscreen BrowserWindows using a fixture display and snapshot. It checks real AppKit click-through policy, non-focusability, isolated renderer bridges, a read-only command surface, and ghost removal on disconnect. There is no helper, socket call, hotkey registration, notice, screen capture, or desktop input in smoke mode. The headless Chrome renderer harness (set `HEADLESS_CHROME` if needed) clicks synthetic controls. `preview/handoff.png` is the rendered component only. Actual hotkey availability, notification delivery, display positioning and physical-input classification require an owner-run test. A disarmed process's syscall progress proves it is responding, **not** that the HID device or ownership protocol is hardware-attested.

**Security.** Local ASAR-only files, sandboxed renderers, context isolation, no network, no webviews, denied permissions/navigation/downloads, an exact top-level sender ACL, and separate read-only overlay preload. Production fuses disable RunAsNode, Node inspector/environment switches and file-protocol privileges; ASAR integrity validation is enabled. The local ad-hoc signature is not notarization or protection from an attacker who already controls this macOS account. See [CONTRACT.md](CONTRACT.md) for liveness and race handling.
