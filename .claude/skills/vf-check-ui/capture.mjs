/**
 * Capture screenshots of every void_furnace operator UI page.
 *
 * Usage:
 *   node <this-file>                       # all 3 pages
 *   node <this-file> --pages flow,health   # subset
 *
 * Saves PNGs to .ui-check-evidence/<timestamp>/ in the project root.
 * Modeled on a capture-and-review dashboard-check skill pattern.
 */

import { chromium } from "playwright";
import { mkdirSync, existsSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const EVIDENCE_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS);

const BASE_URL = process.env.VF_UI_URL || "http://127.0.0.1:8502";

// Streamlit's URL convention: pages are at /<PageName> with the leading
// digit-and-underscore prefix stripped. Landing (the Flow surface) is
// at /. Operator hosts Submit + Retro tabs; Health hosts the
// iterations table inline.
const ALL_PAGES = [
  { name: "flow",     path: "/",          nav: null },
  { name: "operator", path: "/Operator",  nav: "Operator" },
  { name: "health",   path: "/Health",    nav: "Health" },
];

// Parse --pages flag.
const args = process.argv.slice(2);
let pagesFilter = null;
for (let i = 0; i < args.length; i++) {
  if (args[i] === "--pages" && i + 1 < args.length) {
    pagesFilter = args[i + 1].split(",").map((s) => s.trim());
  }
}
const pages = pagesFilter
  ? ALL_PAGES.filter((p) => pagesFilter.includes(p.name))
  : ALL_PAGES;

async function main() {
  mkdirSync(EVIDENCE_DIR, { recursive: true });
  console.log(`Capturing ${pages.length} page(s) from ${BASE_URL} to ${EVIDENCE_DIR}/`);

  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
  // Reset viewport before each page (in case a prior page's resize
  // bled into the new navigation).
  const resetViewport = async () => page.setViewportSize({ width: 1920, height: 1080 });

  // domcontentloaded (not networkidle): Streamlit's autorefresh websocket
  // keeps the network active and would timeout otherwise.
  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  // Streamlit hydration: wait until the sidebar nav renders. The sidebar
  // is rendered server-side from pages/*.py filenames, so its presence
  // confirms the app is healthy.
  try {
    await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  } catch {
    console.error("ERROR: sidebar never rendered. UI may be down or returning an error page.");
    // Capture anyway so the operator can see what loaded.
  }
  // Settle: give Streamlit's initial render + autorefresh registration time.
  await page.waitForTimeout(1500);

  let failures = 0;
  for (const p of pages) {
    try {
      await resetViewport();
      if (p.nav) {
        // Streamlit's sidebar nav is `<a>` elements inside the sidebar.
        // Click by visible text. Click before navigating via URL because
        // direct goto to /Page often loses sidebar state.
        const link = page.locator('[data-testid="stSidebar"] a', { hasText: p.nav }).first();
        if ((await link.count()) > 0) {
          await link.click();
        } else {
          // Fallback: any anchor matching by text
          const fallback = page.getByText(p.nav, { exact: true }).first();
          await fallback.click();
        }
      } else {
        // Landing page: navigate to root (in case we were elsewhere).
        await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 15000 });
      }
      // Wait for the new page's main content to render. The data-testid
      // for the main column is stable across Streamlit versions.
      await page.waitForSelector('[data-testid="stMain"]', { timeout: 15000 }).catch(() => {});
      // Settle: snapshot BEFORE the first autorefresh fires (5-30s
      // depending on page). Streamlit's initial render is ~1s; capture
      // at ~2s leaves headroom for the heaviest page (Flow, which does
      // a gh API call inside `collect_issue_stages`).
      await page.waitForTimeout(2000);

      // Resize viewport to match stMain's full scrollHeight before
      // capturing. Streamlit puts its scrollable content inside an inner
      // container, NOT in document.body — so Playwright's `fullPage`
      // option only captures up to body.scrollHeight (often 0 or
      // viewport-bound) and silently truncates the tail of the page.
      // Without this, anything below the first viewport is missed
      // (e.g. Health's "Operator actions" + "Factory tick scheduler"
      // sections that landed below "Last 10 ticks").
      const mainHeight = await page.evaluate(() => {
        const main = document.querySelector('[data-testid="stMain"]');
        return main ? main.scrollHeight : 0;
      });
      if (mainHeight > 1080) {
        await page.setViewportSize({ width: 1920, height: mainHeight + 40 });
        // Give Streamlit a tick to repaint after viewport resize.
        await page.waitForTimeout(300);
      }

      const out = resolve(EVIDENCE_DIR, `${p.name}.png`);
      await page.screenshot({ path: out, fullPage: true });
      console.log(`  ok ${p.name.padEnd(11)} -> ${out}`);
    } catch (err) {
      failures++;
      console.error(`  FAIL ${p.name}: ${err.message.split("\n")[0]}`);
    }
  }

  await browser.close();
  console.log(`\nDone. ${pages.length - failures}/${pages.length} pages captured. Screenshots in ${EVIDENCE_DIR}/`);
  if (failures > 0) process.exit(1);
}

main().catch((err) => {
  console.error("Fatal:", err.message);
  process.exit(1);
});
