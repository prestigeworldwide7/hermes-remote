import React, { useState, useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import "./overlay.css";
function Ghost() {
  const [p, set] = useState(null),
    ref = useRef();
  useEffect(() => {
    let timer;
    const off = window.ghost.subscribe((point) => {
      clearTimeout(timer);
      set(point);
      if (point?.stage === "click") timer = setTimeout(() => set(null), 620);
    });
    return () => {
      off();
      clearTimeout(timer);
    };
  }, []);
  useEffect(() => {
    if (p && ref.current) {
      ref.current.style.left = `${p.x * 100}%`;
      ref.current.style.top = `${p.y * 100}%`;
    }
  }, [p]);
  return p ? (
    <div ref={ref} className={"ghost " + p.stage} key={`${p.seq}-${p.stage}`}>
      <i />
      <svg viewBox="0 0 24 30">
        <path
          d="M2 2v23l6-6 5 9 4-2-5-9 9-1z"
          fill="#c4f0b2"
          stroke="#243324"
          strokeWidth="1.7"
        />
      </svg>
      <span>Hermes</span>
    </div>
  ) : null;
}
createRoot(document.getElementById("root")).render(<Ghost />);
