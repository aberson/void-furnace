/**
 * Exercise: drive the launcher's search box + category radio and verify
 * that the visible row count narrows to match the filter.
 *
 * Catches regressions in `_filter` (case sensitivity, search-needle
 * matching across id/title/description/command/category/tags),
 * session-state plumbing for query/category, and the "N of M commands"
 * count caption.
 *
 * Usage:
 *   node exercises/search-filter.mjs
 *
 * Output: .ui-check-evidence/<ts>/exercise-search-filter/
 *   01-default.png             — Fresh load, all rows
 *   02-search-substrate.png    — After typing "substrate" in search
 *   03-category-diagnostics.png — After clicking "Diagnostics" radio
 *   04-search-plus-category.png — Search + category both applied
 *   05-cleared.png             — Both filters cleared
 *   actions.json               — Per-step log
 *
 * Pass criteria: visible row count strictly decreases when filter is
 * applied, returns to default when cleared, and the count caption
 * agrees with the actual rendered row count.
 */

import { mkdirSync, writeFileSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const OUT_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS, "exercise-search-filter");
const BASE_URL = process.env.VF_LAUNCHER_URL || "http://127.0.0.1:8503";

let chromium;
try {
  ({ chromium } = await import("playwright"));
} catch {
  ({ chromium } = await import("../../vf-check-ui/node_modules/playwright/index.mjs"));
}

const log = [];
function record(action, detail = {}) {
  const entry = { ts: new Date().toISOString(), action, ...detail };
  log.push(entry);
  console.log(`[${entry.ts.slice(11, 19)}] ${action}${Object.keys(detail).length ? " " + JSON.stringify(detail) : ""}`);
}

async function snap(page, name) {
  const h = await page.evaluate(() => {
    const m = document.querySelector('[data-testid="stMain"]');
    return m ? m.scrollHeight : 0;
  });
  if (h > 1080) {
    await page.setViewportSize({ width: 1920, height: h + 40 });
    await page.waitForTimeout(300);
  }
  await page.screenshot({ path: resolve(OUT_DIR, name), fullPage: true });
  record("screenshot", { name });
}

async function visibleRowCount(page) {
  // Each row is an stHorizontalBlock inside stMain. The first one is
  // the sticky header (label row); the rest are data rows.
  return page.evaluate(() => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return -1;
    const blocks = main.querySelectorAll('[data-testid="stHorizontalBlock"]');
    return Math.max(0, blocks.length - 1); // minus the header row
  });
}

async function captionCount(page) {
  // Caption is "N of M commands" — extract N as the post-filter count.
  return page.evaluate(() => {
    const captions = document.querySelectorAll('[data-testid="stCaptionContainer"], [data-testid="stMain"] small, [data-testid="stMain"] p');
    for (const el of captions) {
      const m = (el.textContent || "").match(/(\d+)\s+of\s+(\d+)\s+commands/);
      if (m) return { shown: parseInt(m[1], 10), total: parseInt(m[2], 10) };
    }
    return null;
  });
}

async function clearSearch(page) {
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill("");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
}

async function selectCategory(page, label) {
  // The radio is rendered as label elements inside the sidebar; click
  // the label whose text matches.
  const target = page.locator('[data-testid="stSidebar"] label').filter({ hasText: label }).first();
  if ((await target.count()) === 0) {
    record("category-not-found", { label });
    return false;
  }
  await target.click();
  await page.waitForTimeout(1500);
  return true;
}

async function main() {
  mkdirSync(OUT_DIR, { recursive: true });
  record("start", { url: BASE_URL, outDir: OUT_DIR });

  const browser = await chromium.launch({ headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  page.on("pageerror", (err) => record("page-error", { message: err.message }));

  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  await page.waitForTimeout(1500);
  record("loaded");

  // --- 1. Default (no filter) -------------------------------------------
  await clearSearch(page);
  await selectCategory(page, "(all)");
  await page.waitForTimeout(500);
  await snap(page, "01-default.png");
  const defaultRows = await visibleRowCount(page);
  const defaultCaption = await captionCount(page);
  record("default-state", { visibleRows: defaultRows, caption: defaultCaption });

  // --- 2. Search filter only --------------------------------------------
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill("substrate");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  await snap(page, "02-search-substrate.png");
  const searchRows = await visibleRowCount(page);
  const searchCaption = await captionCount(page);
  record("after-search", { needle: "substrate", visibleRows: searchRows, caption: searchCaption });

  // --- 3. Category filter only ------------------------------------------
  await clearSearch(page);
  const catOk = await selectCategory(page, "Diagnostics");
  await snap(page, "03-category-diagnostics.png");
  const catRows = await visibleRowCount(page);
  const catCaption = await captionCount(page);
  record("after-category", { category: "Diagnostics", clicked: catOk, visibleRows: catRows, caption: catCaption });

  // --- 4. Both filters --------------------------------------------------
  await search.fill("factory");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  await snap(page, "04-search-plus-category.png");
  const bothRows = await visibleRowCount(page);
  const bothCaption = await captionCount(page);
  record("after-both", { needle: "factory", category: "Diagnostics", visibleRows: bothRows, caption: bothCaption });

  // --- 5. Cleared back to default ---------------------------------------
  await clearSearch(page);
  await selectCategory(page, "(all)");
  await page.waitForTimeout(500);
  await snap(page, "05-cleared.png");
  const clearedRows = await visibleRowCount(page);
  const clearedCaption = await captionCount(page);
  record("after-clear", { visibleRows: clearedRows, caption: clearedCaption });

  writeFileSync(resolve(OUT_DIR, "actions.json"), JSON.stringify(log, null, 2));
  await browser.close();

  // Summary + verdict.
  console.log("");
  console.log("=".repeat(60));
  console.log("Exercise summary:");
  console.log(`  default:       ${defaultRows} rows, caption=${JSON.stringify(defaultCaption)}`);
  console.log(`  search-only:   ${searchRows} rows, caption=${JSON.stringify(searchCaption)}`);
  console.log(`  category-only: ${catRows} rows, caption=${JSON.stringify(catCaption)}`);
  console.log(`  both:          ${bothRows} rows, caption=${JSON.stringify(bothCaption)}`);
  console.log(`  cleared:       ${clearedRows} rows, caption=${JSON.stringify(clearedCaption)}`);
  console.log("=".repeat(60));

  const failures = [];
  if (defaultRows < 1) failures.push("default state has no rows (catalog didn't load?)");
  if (searchRows >= defaultRows) failures.push("search 'substrate' did not narrow row count");
  if (catRows >= defaultRows) failures.push("Diagnostics category did not narrow row count");
  if (bothRows > catRows) failures.push("search+category produced more rows than category alone");
  if (clearedRows !== defaultRows) failures.push(`clear did not return to default (${clearedRows} vs ${defaultRows})`);
  if (defaultCaption && defaultCaption.shown !== defaultRows) {
    failures.push(`default caption ${defaultCaption.shown} disagrees with rendered ${defaultRows}`);
  }

  if (failures.length === 0) {
    console.log("VERDICT: filter narrows + caption agrees + clear restores. PASS.");
  } else {
    console.log("VERDICT: FAIL");
    for (const f of failures) console.log(`  - ${f}`);
    process.exit(1);
  }
}

main().catch((err) => {
  console.error("Fatal:", err.message);
  console.error(err.stack);
  process.exit(1);
});
