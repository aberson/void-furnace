/**
 * Capture screenshots of the void_furnace operator-launcher UI in
 * various states (default / filtered / run-panel-open / add-form-open).
 *
 * Usage:
 *   node <this-file>                                    # all 4 states
 *   node <this-file> --states default,filtered         # subset
 *
 * Saves PNGs to .ui-check-evidence/<timestamp>/ in the project root.
 * Modeled on the sibling vf-check-ui/capture.mjs.
 */

import { mkdirSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const EVIDENCE_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS);

const BASE_URL = process.env.VF_LAUNCHER_URL || "http://127.0.0.1:8503";

// Try the local node_modules first, fall back to vf-check-ui's install
// (the operator probably already ran `npm install` there).
let chromium;
try {
  ({ chromium } = await import("playwright"));
} catch {
  ({ chromium } = await import("../vf-check-ui/node_modules/playwright/index.mjs"));
}

const ALL_STATES = ["default", "filtered", "run-args", "add-form"];

// Parse --states flag.
const args = process.argv.slice(2);
let statesFilter = null;
for (let i = 0; i < args.length; i++) {
  if (args[i] === "--states" && i + 1 < args.length) {
    statesFilter = args[i + 1].split(",").map((s) => s.trim());
  }
}
const states = statesFilter
  ? ALL_STATES.filter((s) => statesFilter.includes(s))
  : ALL_STATES;

// Streamlit puts scrollable content inside an inner stMain container.
// fullPage screenshots capture only document.body.scrollHeight, which
// is often viewport-bound and truncates the tail. Resize the viewport
// to stMain's actual height before capture.
async function resizeToContent(page) {
  const h = await page.evaluate(() => {
    const m = document.querySelector('[data-testid="stMain"]');
    return m ? m.scrollHeight : 0;
  });
  if (h > 1080) {
    await page.setViewportSize({ width: 1920, height: h + 40 });
    await page.waitForTimeout(300);
  }
}

async function snap(page, name) {
  await resizeToContent(page);
  const out = resolve(EVIDENCE_DIR, `launcher-${name}.png`);
  await page.screenshot({ path: out, fullPage: true });
  console.log(`  ok ${name.padEnd(12)} -> ${out}`);
  return out;
}

async function resetState(page) {
  // Reload the page to clear Streamlit session state. Search, category,
  // run-panel id, edit-form id, and add-form flag all live in
  // st.session_state — a reload re-initiates the WebSocket and starts
  // fresh. Clearing the sidebar inputs alone (prior approach) does NOT
  // clear run_state_key / edit_state_key / show_add_key, so the next
  // capture renders ON TOP of the prior panel (visible bleed in the
  // first run of this skill on 2026-05-26).
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.reload({ waitUntil: "domcontentloaded", timeout: 15000 });
  await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  await page.waitForTimeout(1500);
}

async function captureDefault(page) {
  await resetState(page);
  return snap(page, "default");
}

async function captureFiltered(page) {
  await resetState(page);
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill("substrate");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  return snap(page, "filtered");
}

async function captureRunArgs(page) {
  await resetState(page);
  // Filter the grid down so the target row is at the top (avoids
  // scrolling). `gh-issue-view-target` is the canonical arg-bearing
  // entry; its title contains "View target issue".
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill("view target issue");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  // The ▶ button label is "▶" and is the first button on its row.
  // Click the first button in the main area after the header.
  const runButtons = page.locator('[data-testid="stMain"] button', { hasText: "▶" });
  const count = await runButtons.count();
  if (count === 0) {
    console.error("  WARN run-args: no ▶ button found after filtering");
    return snap(page, "run-args");
  }
  await runButtons.first().click();
  await page.waitForTimeout(2000); // panel rerender
  return snap(page, "run-args");
}

async function captureAddForm(page) {
  await resetState(page);
  const addBtn = page
    .locator('[data-testid="stSidebar"] button', { hasText: "+ Add command" })
    .first();
  if ((await addBtn.count()) === 0) {
    console.error("  WARN add-form: + Add command button not found");
    return snap(page, "add-form");
  }
  await addBtn.click();
  await page.waitForTimeout(1500);
  return snap(page, "add-form");
}

const HANDLERS = {
  "default": captureDefault,
  "filtered": captureFiltered,
  "run-args": captureRunArgs,
  "add-form": captureAddForm,
};

async function main() {
  mkdirSync(EVIDENCE_DIR, { recursive: true });
  console.log(`Capturing ${states.length} state(s) from ${BASE_URL} to ${EVIDENCE_DIR}/`);

  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });

  // Bubble page-side errors back to stdout so the operator sees them.
  page.on("pageerror", (err) => console.error(`  page-error: ${err.message}`));

  // domcontentloaded (not networkidle): Streamlit's autorefresh websocket
  // keeps the network active and would timeout otherwise.
  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  try {
    await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  } catch {
    console.error("ERROR: sidebar never rendered. Launcher may be down or returning an error page.");
    // Capture anyway so the operator can see what loaded.
  }
  // Settle: give Streamlit's initial render time.
  await page.waitForTimeout(1500);

  let failures = 0;
  for (const s of states) {
    try {
      const h = HANDLERS[s];
      if (!h) {
        console.error(`  unknown state: ${s}`);
        failures++;
        continue;
      }
      await h(page);
    } catch (err) {
      failures++;
      console.error(`  FAIL ${s}: ${err.message.split("\n")[0]}`);
    }
  }

  await browser.close();
  console.log(`\nDone. ${states.length - failures}/${states.length} states captured. Screenshots in ${EVIDENCE_DIR}/`);
  if (failures > 0) process.exit(1);
}

main().catch((err) => {
  console.error("Fatal:", err.message);
  process.exit(1);
});
