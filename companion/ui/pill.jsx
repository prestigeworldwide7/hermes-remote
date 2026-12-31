import React, { useState, useEffect, useLayoutEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import "./pill.css";
const labels = {
  AGENT_DRIVING: "Hermes is driving",
  USER_DRIVING: "You have control",
  WAITING_FOR_USER: "Waiting for you",
  PAUSED: "Paused",
  DONE: "Task ended",
};
const steps = {
  AGENT_DRIVING: "Checking the screen…",
  USER_DRIVING: "Your mouse and keyboard are yours.",
  WAITING_FOR_USER: "Review the next step below.",
  PAUSED: "No desktop actions are running.",
  DONE: "No agent actions are running. End the remote session on your phone.",
};
// A global accelerator and the focused DOM button do not share an event ID.
// Don't make any Space key (even a lone key-up) a consent gesture.
function noSpaceConsent(e) {
  if (e.code === "Space" || e.key === " ") e.preventDefault();
}
const consentKeys = {
  onKeyDown: noSpaceConsent,
  onKeyUp: noSpaceConsent,
  title: "Click or press Enter to confirm. Space never grants control.",
};
function ModelNotice() {
  return (
    <p className="model-note">
      The managed worker sends your task and privacy-checked screen images to
      desktop-vision, the local model on this Mac (127.0.0.1). Each desktop
      action needs your approval.
    </p>
  );
}
function Emblem() {
  return (
    <svg className="emblem" viewBox="0 0 32 32" aria-hidden="true">
      <g stroke="currentColor" strokeWidth="2.4" strokeLinecap="round">
        <path d="M5 16h7m-4-5h9m-7-5h15M10 24l14-14m-6 15 8-8" />
      </g>
    </svg>
  );
}
function App() {
  const [v, set] = useState({ state: null, healthy: false }),
    [msg, say] = useState(""),
    [editing, edit] = useState(false),
    [draft, type] = useState(""),
    [busy, wait] = useState(false);
  const surface = useRef(),
    busyRef = useRef(false);
  const s = v.state,
    p = s?.pending,
    h = s?.handoff,
    phase = s?.phase,
    review = !!p && !p.approved,
    stopped = phase === "DONE";
  const human = ["USER_DRIVING", "WAITING_FOR_USER", "PAUSED"].includes(phase);
  // The phone is driving: this bar takes no clicks, so it offers none.
  const remote = s?.phone === true;
  useEffect(() => {
    let live = true,
      seen = false;
    const off = window.hr.subscribe((val) => {
      seen = true;
      if (live) set(val);
    });
    window.hr.initial().then((val) => {
      if (live && !seen) set(val);
    });
    return () => {
      live = false;
      off();
    };
  }, []);
  useEffect(() => {
    say("");
    edit(false);
  }, [s?.epoch]);
  useLayoutEffect(() => {
    const obs = new ResizeObserver(() =>
      window.hr.resize(
        Math.ceil(surface.current.getBoundingClientRect().height),
      ),
    );
    obs.observe(surface.current);
    return () => obs.disconnect();
  }, []);
  async function run(op, extras = {}) {
    const safe = ["stop", "pause", "take_control"].includes(op);
    if (!safe && busyRef.current) return;
    const q = safe ? { op } : { op, epoch: s?.epoch, ...extras };
    if (!safe) {
      wait(true);
      busyRef.current = true;
    }
    say("");
    try {
      if (!(await window.hr.command(q))) throw Error();
      if (op === "set_task") {
        type("");
        edit(false);
      }
    } catch {
      say(
        "Request not confirmed. Check the current state before trying again.",
      );
    } finally {
      if (!safe) {
        wait(false);
        busyRef.current = false;
      }
    }
  }
  const arming = phase === "PAUSED" && s.arm_requested && !p;
  const title = arming
    ? "Preparing phone handback"
    : review
      ? "Approval needed"
      : remote
        ? "Your phone has control"
        : labels[phase] || "Disconnected";
  const subtitle = !s
    ? "Cannot verify the coordinator. Agent controls are locked."
    : arming
      ? "Desktop actions are paused. Take control to cancel."
      : remote
        ? "Clicks pass through this bar. Hand back from your phone."
        : phase === "AGENT_DRIVING" && s.checking
          ? "Checking what changed…"
          : (phase === "DONE" ? s.summary : s.step) || steps[phase];
  return (
    <main
      ref={surface}
      id="surface"
      data-state={review ? "review" : phase || "offline"}
      data-remote={remote ? "" : undefined}
    >
      <header className="pill">
        <Emblem />
        <div className="identity">
          <div className="topline">
            <span className="dot" />
            <strong>{title}</strong>
          </div>
          <div title={subtitle} className="step">
            {subtitle}
          </div>
        </div>
        <nav aria-label="Desktop controls">
          <button
            className={human ? "" : "primary"}
            aria-label="Take control"
            aria-keyshortcuts="Meta+Shift+Space"
            title="⌘⇧Space takes control only. It never hands back or approves."
            disabled={remote || phase === "USER_DRIVING"}
            onClick={() => run("take_control")}
          >
            Take control <kbd aria-hidden="true">⌘⇧Space</kbd>
          </button>
          <button
            className="tool"
            aria-label="Pause"
            title="Pause"
            disabled={remote || stopped || phase === "PAUSED"}
            onClick={() => run("pause")}
          >
            <svg viewBox="0 0 16 16">
              <path d="M5 3v10M11 3v10" />
            </svg>
          </button>
          <button
            className="tool stop"
            aria-label="Stop"
            title="Stop task (does not disconnect your phone)"
            disabled={remote || stopped}
            onClick={() => run("stop")}
          >
            <svg viewBox="0 0 16 16">
              <rect x="4" y="4" width="8" height="8" rx="1" />
            </svg>
          </button>
        </nav>
      </header>
      {!remote &&
        (review || h || human || stopped || msg || (!v.healthy && s)) && (
          <section className="card" key={`${phase}:${s?.epoch}:${p?.id ?? ""}`}>
            {review ? (
              <>
                <div className="eyebrow">
                  ACTION REVIEW <span>ONE ACTION ONLY</span>
                </div>
                <h1>{p.label}</h1>
                {p.detail && <pre>{p.detail}</pre>}
                <ModelNotice />
                <div className="actions">
                  <button onClick={() => run("deny", { id: p.id })}>
                    Deny
                  </button>
                  <button
                    className="primary"
                    disabled={
                      !v.healthy || busy || phase !== "WAITING_FOR_USER"
                    }
                    {...consentKeys}
                    onClick={() => run("approve", { id: p.id })}
                  >
                    Approve once
                  </button>
                </div>
              </>
            ) : h ? (
              <>
                <div className="eyebrow">
                  HANDOFF <span>HERMES REMOTE</span>
                </div>
                <h1>{h.reason}</h1>
                <p>{h.user_instruction}</p>
                <div className="resume">
                  <b>After handback</b>
                  <span>{h.resume_plan}</span>
                </div>
              </>
            ) : (human || stopped) && !p && !arming ? (
              <div className="meta">
                <span>HERMES REMOTE</span>
                <button className="text" onClick={() => edit(!editing)}>
                  {editing ? "Cancel" : stopped ? "New task" : "Set task"}
                </button>
              </div>
            ) : null}
            {human &&
              !p &&
              !s.arm_requested &&
              Number.isSafeInteger(s.epoch) && (
                <>
                  <ModelNotice />
                  <div className="actions">
                    <button
                      className="primary"
                      disabled={!v.healthy || busy}
                      {...consentKeys}
                      onClick={() => run("hand_back")}
                    >
                      Done, hand back
                    </button>
                  </div>
                </>
              )}
            {editing && (human || stopped) && !p && !arming && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  run("set_task", { task: draft });
                }}
              >
                <label htmlFor="task">Task for Hermes</label>
                <textarea
                  id="task"
                  placeholder="Describe the task. Don’t include private information."
                  maxLength={1000}
                  value={draft}
                  onChange={(e) => type(e.target.value)}
                />
                <button disabled={!draft.trim() || busy}>Save task</button>
              </form>
            )}
            {s && !v.healthy && !stopped && !arming && (
              <p role="alert" className="warn">
                Safety monitor unavailable. Agent controls are locked.
              </p>
            )}
            {msg && (
              <p role="alert" className="warn">
                {msg}
              </p>
            )}
          </section>
        )}
    </main>
  );
}
createRoot(document.getElementById("root")).render(<App />);
