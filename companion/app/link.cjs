"use strict";
// One native child, one outstanding ARM. An ACK is proof of a new baseline; merely writing ARM is not.
class MonitorLink {
  constructor({ write, fault, edge, progress, now = () => performance.now() }) {
    Object.assign(this, { write, fault, edge, progress, now });
    this.count = null;
    this.last = -Infinity;
    this.armed = false;
    this.dead = false;
    this.pending = null;
  }
  healthy() {
    return !this.dead && this.now() - this.last < 1200;
  }
  arm() {
    if (!this.healthy())
      return Promise.reject(Error("Input monitor unavailable"));
    if (this.armed) return Promise.resolve();
    if (this.pending) return this.pending.promise;
    let yes, no;
    const promise = new Promise((a, b) => {
      yes = a;
      no = b;
    });
    this.pending = {
      promise,
      yes,
      no,
      timer: setTimeout(() => this.lost(), 450),
    };
    try {
      this.write("ARM\n");
    } catch {
      this.lost();
    }
    return promise;
  }
  disarm() {
    if (this.pending) {
      this.lost();
      return;
    }
    if (this.armed) {
      this.armed = false;
      try {
        this.write("DISARM\n");
      } catch {
        this.lost();
      }
    }
  }
  line(s) {
    if (this.dead) return;
    if (s === "READY" && this.pending) {
      this.last = this.now();
      this.armed = true;
      clearTimeout(this.pending.timer);
      this.pending.yes();
      this.pending = null;
      return;
    }
    if (s === "INPUT" && this.armed) {
      this.armed = false;
      this.edge();
      return;
    }
    this.lost();
  }
  check() {
    if (this.dead) return;
    if (this.last !== -Infinity && !this.healthy()) return this.lost();
    try {
      const c = this.progress();
      if (!Number.isInteger(c)) throw Error();
      if (this.count !== null && c !== this.count) this.last = this.now();
      this.count = c;
      if (!this.armed && !this.pending) this.write("DISARM\n");
    } catch {
      this.lost();
    }
  }
  lost() {
    if (this.dead) return;
    this.dead = true;
    this.armed = false;
    if (this.pending) {
      clearTimeout(this.pending.timer);
      this.pending.no(Error("Monitor did not arm"));
      this.pending = null;
    }
    this.fault();
  }
}
module.exports = { MonitorLink };
