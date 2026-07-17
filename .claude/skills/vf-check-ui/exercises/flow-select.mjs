/**
 * Exercise: navigate to Flow, click the first row, screenshot before+after.
 *
 * Surfaces the row-selection bug that broke M2 phase 1 on 2026-05-25:
 * "I click the box and nothing appears, then it unclicks on its own."
 *
 * The detail view should be an `st.expander` containing the issue's title
 * and child widgets (transcript tail, PR comments, operator-overrides
 * expander). It renders inline below the table when
 * st.session_state["flow_selected_issue"] is set.
 *
 * Usage:
 *   node exercises/flow-select.mjs
 *
 * Output:
 *   .ui-check-evidence/<ts>/exercise-flow-select/
 *     1-flow-list.png        — Flow page on first load
 *     2-after-click.png      — Same page after clicking the first row's checkbox
 *     3-after-3s.png         — Same page 3s later (covers the 5s autorefresh)
 *     4-after-10s.png        — Same page 10s later (autorefresh definitely fired)
 *   Plus a JSON log of every action.
 */

import { chromium } from "playwright";
import { mkdirSync, writeFileSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const OUT_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS, "exercise-flow-select");
const BASE_URL = process.env.VF_UI_URL || "http://127.0.0.1:8502";

const log = [];
function record(action, detail = {}) {
  const entry = { ts: new Date().toISOString(), action, ...detail };
  log.push(entry);
  console.log(`[${entry.ts.slice(11, 19)}] ${action}${Object.keys(detail).length ? " " + JSON.stringify(detail) : ""}`);
}

async function main() {
  mkdirSync(OUT_DIR, { recursive: true });
  record("start", { url: BASE_URL, outDir: OUT_DIR });

  const browser = await chromium.launch({ headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();

  // Bubble page-side errors back to stdout so the operator sees them.
  page.on("pageerror", (err) => record("page-error", { message: err.message }));
  page.on("console", (msg) => {
    if (msg.type() === "error") record("console-error", { text: msg.text() });
  });

  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  record("loaded-root");

  // Wait for sidebar; otherwise the page may not have hydrated.
  await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  record("sidebar-ready");

  // Navigate to Flow via the sidebar.
  const flowLink = page.locator('[data-testid="stSidebar"] a', { hasText: "Flow" }).first();
  await flowLink.click();
  record("clicked-Flow-nav");

  // Wait for main content to render. The Flow page's collect_issue_stages
  // does a gh API call; give it room (up to ~10s on a slow round-trip).
  await page.waitForSelector('[data-testid="stMain"]', { timeout: 20000 });
  await page.waitForTimeout(3000); // Settle the dataframe + autorefresh registration.
  record("flow-main-ready");

  // Snapshot the list view.
  await page.screenshot({ path: resolve(OUT_DIR, "1-flow-list.png"), fullPage: true });
  record("screenshot", { name: "1-flow-list.png" });

  // Find the first row's selection checkbox. Streamlit dataframe with
  // selection_mode="single-row" renders a column of checkboxes as the
  // first column. The DOM is glide-data-grid based, so the checkbox is
  // inside the canvas — pure DOM click doesn't always work.
  //
  // Try multiple strategies in order:
  //   1. Click the first <input type="checkbox"> we can find inside stMain
  //      (works for st.checkbox-based selection if any).
  //   2. Click the leftmost cell of the first row using glide-data-grid's
  //      canvas — Playwright .click() on the canvas at a specific x,y
  //      simulates a click event the grid intercepts.
  let clicked = false;
  const checkboxes = page.locator('[data-testid="stMain"] input[type="checkbox"]');
  const cbCount = await checkboxes.count();
  record("checkbox-probe", { count: cbCount });
  if (cbCount > 0) {
    await checkboxes.first().click();
    record("clicked-checkbox", { which: "first input[type=checkbox]" });
    clicked = true;
  } else {
    // glide-data-grid canvas approach. Click at the top-left of the
    // visible canvas, where the row-selection column should be.
    const canvas = page.locator('[data-testid="stMain"] canvas').first();
    if ((await canvas.count()) > 0) {
      const box = await canvas.boundingBox();
      if (box) {
        // The selection checkbox column is the first column. Header
        // height ~36px, row height ~32px. Click the center of row 0's
        // selection cell: roughly (box.x + 16, box.y + 52).
        const clickX = box.x + 16;
        const clickY = box.y + 52;
        await page.mouse.click(clickX, clickY);
        record("clicked-canvas", { x: clickX, y: clickY, boxOrigin: { x: box.x, y: box.y } });
        clicked = true;
      } else {
        record("canvas-boundingBox-null");
      }
    } else {
      record("no-canvas-found");
    }
  }

  if (!clicked) {
    record("FATAL: could not locate a clickable row-selection element");
    await page.screenshot({ path: resolve(OUT_DIR, "2-after-click.png"), fullPage: true });
    writeFileSync(resolve(OUT_DIR, "actions.json"), JSON.stringify(log, null, 2));
    await browser.close();
    process.exit(2);
  }

  // Give Streamlit's on_select="rerun" time to fire and render the detail.
  await page.waitForTimeout(2000);
  await page.screenshot({ path: resolve(OUT_DIR, "2-after-click.png"), fullPage: true });
  record("screenshot", { name: "2-after-click.png" });

  // Look for the detail-view expander. Per Flow.py the detail expander
  // label starts with "#<issue_number> — ...". We don't know the exact
  // number, but any expander with `aria-label` starting "#" is a match.
  const detailExpander = page.locator('[data-testid="stExpander"]', { hasText: /^#\d+/ }).first();
  const detailVisible = await detailExpander.isVisible().catch(() => false);
  record("detail-visible-after-click", { visible: detailVisible });

  // Wait 3s and capture again — covers the 5s autorefresh for selected state.
  await page.waitForTimeout(3000);
  await page.screenshot({ path: resolve(OUT_DIR, "3-after-3s.png"), fullPage: true });
  const detailVisible3 = await detailExpander.isVisible().catch(() => false);
  record("screenshot", { name: "3-after-3s.png", detailVisible: detailVisible3 });

  // Wait another 7s (total 10s after click) and capture — autorefresh
  // definitely fired. With the 150e831 set-only-sync fix, detail should
  // still be visible.
  await page.waitForTimeout(7000);
  await page.screenshot({ path: resolve(OUT_DIR, "4-after-10s.png"), fullPage: true });
  const detailVisible10 = await detailExpander.isVisible().catch(() => false);
  record("screenshot", { name: "4-after-10s.png", detailVisible: detailVisible10 });

  writeFileSync(resolve(OUT_DIR, "actions.json"), JSON.stringify(log, null, 2));
  await browser.close();

  // Summary line for the operator.
  console.log("");
  console.log("Detail visibility timeline:");
  console.log(`  immediately after click (+2s): ${detailVisible}`);
  console.log(`  +3s post-click:                ${detailVisible3}`);
  console.log(`  +10s post-click:               ${detailVisible10}`);
  if (!detailVisible && !detailVisible3 && !detailVisible10) {
    console.log("");
    console.log("VERDICT: row click never produced a detail view. The selection is");
    console.log("not registering at all (vs being cleared by autorefresh later).");
    process.exit(1);
  }
  if (detailVisible && !detailVisible10) {
    console.log("");
    console.log("VERDICT: detail appeared but vanished by +10s. Autorefresh is");
    console.log("clobbering selection — the set-only-sync fix did not land or did");
    console.log("not fully resolve the bug.");
    process.exit(1);
  }
  if (detailVisible && detailVisible10) {
    console.log("");
    console.log("VERDICT: detail persists past autorefresh boundary — fix is working.");
  }
}

main().catch((err) => {
  console.error("Fatal:", err.message);
  console.error(err.stack);
  process.exit(1);
});
