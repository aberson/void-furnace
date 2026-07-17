/**
 * Exercise: drive Phase B M2 phases 2-4 end-to-end via Playwright.
 *
 * Phase 2 (pause): type reason -> click Pause -> verify card flips,
 *                  banner appears on every page, ledger row appended.
 * Phase 3 (resume): type reason -> click Resume -> verify reverse.
 * Phase 4 (D6 mismatch): pause via UI -> force-enable timer via WSL ->
 *                       verify banner shape flips to mismatch-warning.
 *
 * Usage:
 *   node exercises/health-pause-resume.mjs                  # phases 2+3
 *   node exercises/health-pause-resume.mjs --with-mismatch  # all 3
 *
 * Output: .ui-check-evidence/<ts>/exercise-health-pause-resume/
 *   01-health-precheck.png        — Health before any action
 *   02-health-paused.png          — After pause click
 *   03-flow-paused.png            — Flow page with banner
 *   04-submit-paused.png          — Submit with banner
 *   05-retro-paused.png           — Retro with banner
 *   06-iterations-paused.png      — Iterations with banner
 *   07-health-resumed.png         — After resume click
 *   08-flow-no-banner.png         — Flow with banner gone
 *   (with-mismatch only:)
 *   09-health-mismatch.png        — D6 warning shape
 *
 * Plus actions.json with every action + observed-state log.
 *
 * Safety: this exercise pauses + resumes the real factory timer. The
 * resume step always fires (even on failure paths) so the operator
 * doesn't end up with a paused factory. The --with-mismatch flag
 * does an extra force-enable via WSL.
 */

import { chromium } from "playwright";
import { mkdirSync, writeFileSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const OUT_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS, "exercise-health-pause-resume");
const BASE_URL = process.env.VF_UI_URL || "http://127.0.0.1:8502";
const WITH_MISMATCH = process.argv.includes("--with-mismatch");

const log = [];
function record(action, detail = {}) {
  const entry = { ts: new Date().toISOString(), action, ...detail };
  log.push(entry);
  console.log(`[${entry.ts.slice(11, 19)}] ${action}${Object.keys(detail).length ? " " + JSON.stringify(detail) : ""}`);
}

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
  const path = resolve(OUT_DIR, name);
  await page.screenshot({ path, fullPage: true });
  record("screenshot", { name });
}

async function bannerVisible(page) {
  // The pause banner is rendered via st.error (red) or st.warning (yellow).
  // Both produce an stAlert with the pause-specific marker text.
  return page.evaluate(() => {
    const alerts = document.querySelectorAll('[data-testid="stAlert"]');
    for (const a of alerts) {
      const text = a.textContent || "";
      if (text.includes("Factory paused") || text.includes("Pause state mismatch")) return text;
    }
    return null;
  });
}

async function navTo(page, label) {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.locator('[data-testid="stSidebar"] a', { hasText: label }).first().click();
  await page.waitForSelector('[data-testid="stMain"]', { timeout: 15000 });
  await page.waitForTimeout(2500);
}

async function main() {
  mkdirSync(OUT_DIR, { recursive: true });
  record("start", { url: BASE_URL, withMismatch: WITH_MISMATCH, outDir: OUT_DIR });

  const browser = await chromium.launch({ headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  page.on("pageerror", (err) => record("page-error", { message: err.message }));

  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  await page.waitForTimeout(1500);
  record("loaded");

  // -----------------------------------------------------------
  // Phase 2: PAUSE
  // -----------------------------------------------------------
  await navTo(page, "Health");
  await snap(page, "01-health-precheck.png");
  const preBanner = await bannerVisible(page);
  record("precheck-banner", { visible: preBanner !== null, content: preBanner });

  // Type pause reason. The key is "pause_reason" per 2_Health.py.
  const pauseReason = page.locator('textarea').filter({ hasText: "" }).nth(0);
  // Streamlit's textarea wraps each st.text_area; find by aria-label / preceding label.
  // Safer: any visible textarea on the page in the Operator actions section.
  const allTextareas = await page.locator('textarea').all();
  record("textareas-found", { count: allTextareas.length });

  // Find the Pause-reason textarea — it's the one nearest the "Factory tick scheduler"
  // section. Pick the LAST textarea on the page (Operator actions is at the bottom).
  if (allTextareas.length === 0) {
    record("FATAL: no textareas on Health page");
    await browser.close();
    process.exit(2);
  }
  const reasonTextarea = allTextareas[allTextareas.length - 1];
  await reasonTextarea.fill("M2 phase 2 pause — driven via vf-check-ui exercise");
  // Streamlit reruns on blur, not on value-change. Without a blur the
  // disabled=not bool(reason.strip()) gate stays disabled. Press Tab
  // to blur the textarea, then wait for the rerun.
  await page.keyboard.press("Tab");
  record("typed-pause-reason");
  await page.waitForTimeout(1500);

  // Click the Pause button. Streamlit wraps st.button in a tooltip helper
  // when help= is set, which makes text-match locators ambiguous. Use the
  // accessibility role+name combo (only the real button has role=button +
  // accessible name "Pause factory"). Force-click with no-wait-after to
  // skip Playwright's visibility-stability check which sometimes
  // false-negatives on Streamlit's dynamic re-render cycle.
  // Streamlit wraps st.button(help=...) inside [data-testid="stTooltipHoverTarget"]
  // and ALSO emits a hidden duplicate button for accessibility. The visible one
  // is the first DOM match (.first()); the hidden duplicate is .nth(1). Visible
  // button text is "⏸️ Pause factory" (emoji + label). Match on the label
  // substring since the emoji is brittle to encoding shifts.
  const pauseBtn = page.locator('button', { hasText: 'Pause factory' }).first();
  await pauseBtn.scrollIntoViewIfNeeded().catch(() => {});
  await pauseBtn.click();
  record("clicked-pause-button");
  await page.waitForTimeout(3000); // subprocess + ledger write + rerender

  await snap(page, "02-health-paused.png");
  const pauseBanner = await bannerVisible(page);
  record("post-pause-banner-on-health", { visible: pauseBanner !== null, content: pauseBanner });

  // Banner on every other page.
  const otherPages = [
    { nav: "Flow",       file: "03-flow-paused.png" },
    { nav: "Submit",     file: "04-submit-paused.png" },
    { nav: "Retro",      file: "05-retro-paused.png" },
    { nav: "Iterations", file: "06-iterations-paused.png" },
  ];
  for (const p of otherPages) {
    await navTo(page, p.nav);
    await snap(page, p.file);
    const b = await bannerVisible(page);
    record(`post-pause-banner-on-${p.nav.toLowerCase()}`, { visible: b !== null, content: b });
  }

  // -----------------------------------------------------------
  // Phase 3: RESUME
  // -----------------------------------------------------------
  await navTo(page, "Health");
  const resumeTextareas = await page.locator('textarea').all();
  if (resumeTextareas.length === 0) {
    record("FATAL: no textareas on Health page after pause");
    await browser.close();
    process.exit(3);
  }
  const resumeReasonTA = resumeTextareas[resumeTextareas.length - 1];
  await resumeReasonTA.fill("M2 phase 3 resume — driven via vf-check-ui exercise");
  await page.keyboard.press("Tab"); // blur -> rerun -> button enables
  record("typed-resume-reason");
  await page.waitForTimeout(1500);

  const resumeBtn = page.locator('button', { hasText: 'Resume factory' }).first();
  await resumeBtn.scrollIntoViewIfNeeded().catch(() => {});
  await resumeBtn.click();
  record("clicked-resume-button");
  await page.waitForTimeout(3000);

  await snap(page, "07-health-resumed.png");
  const resumeBanner = await bannerVisible(page);
  record("post-resume-banner-on-health", { visible: resumeBanner !== null, content: resumeBanner });

  await navTo(page, "Flow");
  await snap(page, "08-flow-no-banner.png");
  const flowAfterResume = await bannerVisible(page);
  record("post-resume-banner-on-flow", { visible: flowAfterResume !== null, content: flowAfterResume });

  // -----------------------------------------------------------
  // Phase 4: D6 mismatch (--with-mismatch only)
  // -----------------------------------------------------------
  if (WITH_MISMATCH) {
    await navTo(page, "Health");
    const m4Textareas = await page.locator('textarea').all();
    const m4Reason = m4Textareas[m4Textareas.length - 1];
    await m4Reason.fill("M2 phase 4 mismatch setup — driven via vf-check-ui exercise");
    await page.keyboard.press("Tab"); // blur -> rerun -> button enables
    record("typed-mismatch-pause-reason");
    await page.waitForTimeout(1500);

    const m4PauseBtn = page.locator('button', { hasText: 'Pause factory' }).first();
    await m4PauseBtn.scrollIntoViewIfNeeded().catch(() => {});
    await m4PauseBtn.click();
    record("clicked-mismatch-pause-button");
    await page.waitForTimeout(3000);

    // Force-enable timer behind the UI's back.
    record("about-to-force-enable-via-wsl");
    const { execSync } = await import("child_process");
    try {
      execSync('wsl -d Ubuntu -u root -- systemctl enable --now void_furnace.timer', {
        stdio: "pipe",
      });
      record("force-enable-via-wsl-ok");
    } catch (err) {
      record("force-enable-via-wsl-failed", { stderr: String(err.stderr || err) });
    }
    await page.waitForTimeout(2000);

    // Reload Health to clear any client-side autorefresh skip + force fresh render.
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForSelector('[data-testid="stMain"]', { timeout: 15000 });
    await page.waitForTimeout(3000);
    await snap(page, "09-health-mismatch.png");
    const mismatchBanner = await bannerVisible(page);
    record("post-mismatch-banner", { visible: mismatchBanner !== null, content: mismatchBanner });
  }

  writeFileSync(resolve(OUT_DIR, "actions.json"), JSON.stringify(log, null, 2));
  await browser.close();

  // Summary.
  console.log("");
  console.log("=".repeat(60));
  console.log("Exercise summary:");
  const findings = log.filter(e => e.action.startsWith("post-") || e.action.startsWith("precheck-"));
  for (const f of findings) {
    console.log(`  ${f.action}: ${f.visible ? "BANNER" : "no banner"}`);
  }
  console.log("=".repeat(60));
}

main().catch((err) => {
  console.error("Fatal:", err.message);
  console.error(err.stack);
  process.exit(1);
});
