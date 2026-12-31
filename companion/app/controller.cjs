"use strict";
const { guard, plan } = require("./guard.cjs");
const { StaleEpoch } = require("./wire.cjs");
class Controller {
  constructor({ rpc, link, publish }) {
    Object.assign(this, { rpc, link, publish });
    this.state = null;
    this.reset = true;
    this.generation = 0;
    this.tail = Promise.resolve();
    this.polling = false;
    this.revoking = 0;
  }
  queue(fn) {
    const p = this.tail.then(fn);
    this.tail = p.catch(() => {});
    return p;
  }
  view() {
    return {
      state: this.state,
      healthy:
        !!this.link()?.healthy() &&
        !this.reset &&
        this.state?.monitor_healthy === true,
    };
  }
  emit() {
    this.publish(this.view());
  }
  // Keep an armed helper watching until a parked state is actually acknowledged.
  invalidate() {
    this.generation++;
    this.state = null;
    this.reset = true;
    this.emit();
  }
  accept(s) {
    if (plan(s) === "DISARM") this.link()?.disarm();
    this.state = s;
    this.emit();
  }
  async poll() {
    if (this.polling || this.revoking) return;
    this.polling = true;
    try {
      await this.queue(async () => {
        const seq = this.generation,
          valid = () => seq === this.generation && !this.revoking;
        try {
          if (!valid()) return;
          if (this.reset) {
            let s;
            try {
              s = await this.rpc({ op: "monitor", healthy: false });
            } catch (e) {
              s = await this.rpc({ op: "status" });
              if (s.phase !== "DONE") throw e;
            }
            if (!valid()) return;
            if (s.phase === "DONE") {
              this.reset = false;
              this.accept(s);
              return;
            }
            if (s.phase === "AGENT_DRIVING" || s.pending || s.arm_requested)
              throw Error("Reset not acknowledged");
            this.link()?.disarm();
            this.reset = false;
          }
          let s = await this.rpc({ op: "status" });
          if (!valid()) return;
          const link = this.link();
          if (s.phase === "AGENT_DRIVING" && !link?.armed) {
            s = await this.rpc({ op: "pause" });
            if (!valid()) return;
          }
          if (s.arm_requested === true && link?.healthy()) {
            // The phone parked the coordinator and revoked the old lease. A
            // heartbeat from the previous epoch (even if armed) is not READY.
            const epoch = s.epoch;
            const intent = (v) =>
              v.arm_requested === true &&
              v.phase === "PAUSED" &&
              !v.pending &&
              v.epoch === epoch;
            if (!intent(s)) throw Error("Ambiguous phone handback");
            this.accept(s); // Show the parked phone request before waiting for READY.
            s = await this.releaseLease(link, epoch, valid);
            if (!valid()) return;
            if (!intent(s) || !link.armed || !link.healthy())
              throw Error("Phone intent changed");
            s = await this.rpc({ op: "hand_back", epoch });
            if (!valid()) return;
          } else if (s.phase !== "DONE") {
            // CAS prevents an ordinary disarmed heartbeat from reviving a
            // lease that a concurrent phone request just revoked.
            try {
              s = await this.rpc({
                op: "monitor",
                healthy: !!link?.healthy(),
                epoch: s.epoch,
              });
            } catch (error) {
              // A definitive CAS refusal isn't transport loss. Read the new
              // parked state; leave its consent untouched until a fresh poll.
              if (!(error instanceof StaleEpoch) || !valid()) throw error;
              s = await this.rpc({ op: "status" });
              if (s.phase === "AGENT_DRIVING") throw error;
            }
            if (!valid()) return;
          }
          this.accept(s);
        } catch {
          if (valid()) this.invalidate();
        }
      });
    } finally {
      this.polling = false;
    }
  }
  async releaseLease(link, epoch, valid) {
    // Both callers hold a freshly confirmed parked state. Replace any older
    // baseline; a duplicate ARM on an armed helper would never produce READY.
    link.disarm();
    await link.arm();
    if (!valid() || !link.armed || !link.healthy())
      throw Error("Release cancelled");
    const ack = await this.rpc({ op: "monitor", healthy: true, epoch });
    if (ack.monitor_healthy !== true || ack.epoch !== epoch)
      throw Error("Lease not acknowledged");
    return ack;
  }
  action(q) {
    if (["stop", "take_control", "pause"].includes(q?.op)) {
      try {
        return this.interrupt(guard(this.state, q, false));
      } catch {
        return Promise.resolve(false);
      }
    }
    const seq = this.generation;
    return this.queue(async () => {
      const valid = () =>
        seq === this.generation && !this.revoking && !this.reset;
      try {
        if (!valid()) return false;
        const link = this.link(),
          fresh = await this.rpc({ op: "status" });
        if (!valid()) return false;
        const req = guard(fresh, q, !!link?.healthy());
        if (["approve", "hand_back"].includes(req.op)) {
          const check = await this.releaseLease(link, q.epoch, valid);
          guard(check, q, link.healthy());
          if (!link.armed || !valid()) return false;
        }
        const s = await this.rpc({ ...req, epoch: q.epoch });
        if (!valid()) return false;
        this.accept(s);
        return true;
      } catch {
        if (valid()) this.invalidate();
        return false;
      }
    });
  }
  // Do not queue a stop or a physical revocation behind reads or approvals. Epoch compare-and-swap at the authority prevents a late release winning this race.
  async interrupt(req) {
    this.revoking++;
    this.invalidate();
    const seq = this.generation;
    try {
      const s = await this.rpc(req);
      if (seq === this.generation) this.accept(s);
      return true;
    } catch {
      if (seq === this.generation) this.invalidate();
      return false;
    } finally {
      this.revoking--;
    }
  }
  revoke(op) {
    return this.interrupt(
      op === "physical_input" ? { op } : { op: "monitor", healthy: false },
    );
  }
}
module.exports = { Controller };
