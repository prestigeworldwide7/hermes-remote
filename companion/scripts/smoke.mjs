import { chromium } from "playwright-core";
import { strict as a } from "node:assert";
import fs from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
// Chromium headless shell only: this fixture has no Electron, sockets, desktop, or privileged API.
const browser = await chromium.launch({
  headless: true,
  executablePath:
    process.env.HEADLESS_CHROME ||
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  args: ["--disable-background-networking", "--disable-component-update"],
});
try {
  const page = await browser.newPage({
    viewport: { width: 668, height: 365 },
    deviceScaleFactor: 2,
  });
  page.setDefaultTimeout(3500);
  const faults = [];
  page.on("pageerror", (e) => faults.push(e.message));
  await page.route(/^https?:/, (r) => r.abort());
  await page.addInitScript(() => {
    window.calls = [];
    window.hr = {
      subscribe(f) {
        window.feed = f;
        return () => {};
      },
      initial: async () => ({ state: null, healthy: false }),
      command: async (q) => {
        window.calls.push(q);
        return true;
      },
      resize: () => {},
    };
  });
  await page.goto(pathToFileURL(path.resolve("build/pill.html")).href);
  const push = (state) =>
    page.evaluate((state) => window.feed({ state, healthy: true }), state);
  const wait = {
    phase: "WAITING_FOR_USER",
    epoch: 7,
    step: "Reviewing the draft",
    summary: "",
    checking: false,
    pending: null,
    pointer: null,
    handoff: {
      reason: "The draft is ready for your review.",
      user_instruction: "Review the highlighted paragraph in your document.",
      resume_plan: "Hermes will check the formatting after you hand back.",
    },
  };
  await push(wait);
  await page.getByText(wait.handoff.user_instruction).waitFor();
  a.match(await page.locator("nav").innerText(), /Take control[\s\S]*⌘⇧Space/);
  a.match(
    await page.locator("section.card").innerText(),
    /task and privacy-checked screen images.*local.*127\.0\.0\.1/is,
  );
  const release = page.getByRole("button", {
    name: "Done, hand back",
    exact: true,
  });
  // The fixture synthesizes DOM keys only, never a system shortcut. Even if
  // Space reaches the focused button without its modifiers, it cannot release.
  async function spaceCannotConsent(button) {
    await button.focus();
    for (const key of ["Meta+Shift+Space", "Space"])
      await page.keyboard.press(key);
    a.deepEqual(await page.evaluate(() => window.calls), []);
  }
  await spaceCannotConsent(release);
  const ret = await page
    .getByRole("button", { name: "Done, hand back", exact: true })
    .boundingBox();
  const pill = await page.locator("header.pill").boundingBox();
  a.ok(
    ret.y >= pill.y + pill.height,
    "Hand back must not replace a takeover target under the same pointer",
  );
  await fs.mkdir("preview", { recursive: true });
  await page
    .locator("#surface")
    .screenshot({ path: "preview/handoff.png", omitBackground: true });
  await page
    .getByRole("button", { name: "Done, hand back", exact: true })
    .click();
  a.deepEqual(await page.evaluate(() => window.calls.pop()), {
    op: "hand_back",
    epoch: 7,
  });
  await push({
    ...wait,
    handoff: null,
    pending: {
      id: "test",
      label: "Click “Save draft” in the editor",
      approved: false,
    },
  });
  const approve = page.getByRole("button", { name: "Approve once" });
  await spaceCannotConsent(approve);
  await approve.press("Enter");
  a.deepEqual(await page.evaluate(() => window.calls.pop()), {
    op: "approve",
    id: "test",
    epoch: 7,
  });
  await push({
    ...wait,
    handoff: null,
    pending: { id: "p", label: "Fixture", approved: true },
  });
  await approve.waitFor({ state: "detached" });
  a.equal(await release.count(), 0);
  a.equal(await approve.count(), 0);
  await push({
    ...wait,
    phase: "PAUSED",
    epoch: 8,
    handoff: null,
    arm_requested: true,
  });
  await page.getByText("Preparing phone handback", { exact: true }).waitFor();
  a.equal(await release.count(), 0);
  await push({ ...wait, phase: "AGENT_DRIVING", pending: null, handoff: null });
  await page.getByRole("button", { name: "Take control", exact: true }).click();
  a.deepEqual(await page.evaluate(() => window.calls.pop()), {
    op: "take_control",
  });
  await page.getByRole("button", { name: "Pause", exact: true }).click();
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await push({
    ...wait,
    phase: "DONE",
    pending: null,
    handoff: null,
    summary: "Draft review complete",
  });
  await page.getByText("Draft review complete").waitFor();
  await page.getByText("Task ended", { exact: true }).waitFor();
  a.equal(await release.count(), 0);
  await page.getByRole("button", {name: "New task"}).click();
  await page.getByLabel("Task for Hermes").fill("Second fixture task");
  await page.getByRole("button", {name: "Save task"}).click();
  a.deepEqual(await page.evaluate(() => window.calls.pop()), {op:"set_task",epoch:7,task:"Second fixture task"});
  await push(null);
  await page.getByText("Disconnected", { exact: true }).waitFor();
  a.deepEqual(faults, []);
  console.log(
    "Renderer smoke: handoff / exact approval / takeover / pause / stop / done / disconnect; synthetic PNG saved.",
  );
} finally {
  await browser.close();
}
