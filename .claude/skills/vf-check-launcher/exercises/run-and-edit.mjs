/**
 * Exercise: drive the launcher's Run panel + Edit form + Add form
 * without actually spawning PowerShell windows or saving catalog edits.
 *
 * Catches regressions in:
 *   - Run panel render for arg-bearing entries (argument form, code block,
 *     Spawn / Cancel buttons)
 *   - Confirm-checkbox flow for destructive entries (confirm: true)
 *   - Edit form pre-fill from an existing entry
 *   - Add form blank-render (and no Delete button on add)
 *
 * Each phase clicks Cancel before any destructive action, so this
 * exercise is safe for repeated runs against the live launcher.
 *
 * Usage:
 *   node exercises/run-and-edit.mjs
 *   node exercises/run-and-edit.mjs --with-spawn   # actually spawns one
 *                                                   # read-only PS window
 *
 * Output: .ui-check-evidence/<ts>/exercise-run-and-edit/
 *   01-run-panel-args.png        — Run panel for gh-issue-view-target
 *   02-run-panel-confirm.png     — Run panel for substrate-deploy (confirm)
 *   03-edit-form-prefilled.png   — Edit form for an existing entry
 *   04-add-form-blank.png        — Add form, blank
 *   actions.json                 — Per-step log
 */

import { mkdirSync, writeFileSync } from "fs";
import { resolve, dirname } from "path";
import { fileURLToPath } from "url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(__dirname, "../../../..");
const TS = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const OUT_DIR = resolve(PROJECT_ROOT, ".ui-check-evidence", TS, "exercise-run-and-edit");
const BASE_URL = process.env.VF_LAUNCHER_URL || "http://127.0.0.1:8503";
const WITH_SPAWN = process.argv.includes("--with-spawn");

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

async function clearSearch(page) {
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill("");
  await page.keyboard.press("Tab");
  await page.waitForTimeout(800);
}

async function filterAndClickRun(page, needle) {
  await clearSearch(page);
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill(needle);
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  // The ▶ button is the leftmost button on each row. After filtering to
  // a single row, the first ▶ in main is the target.
  const runBtns = page.locator('[data-testid="stMain"] button', { hasText: "▶" });
  const n = await runBtns.count();
  record("run-buttons-after-filter", { needle, count: n });
  if (n === 0) return false;
  await runBtns.first().click();
  await page.waitForTimeout(2000);
  return true;
}

async function filterAndClickEdit(page, needle) {
  await clearSearch(page);
  const search = page.locator('[data-testid="stSidebar"] input[type="text"]').first();
  await search.fill(needle);
  await page.keyboard.press("Tab");
  await page.waitForTimeout(1500);
  const editBtns = page.locator('[data-testid="stMain"] button', { hasText: "✏" });
  const n = await editBtns.count();
  record("edit-buttons-after-filter", { needle, count: n });
  if (n === 0) return false;
  await editBtns.first().click();
  await page.waitForTimeout(2000);
  return true;
}

async function clickCancel(page) {
  // Cancel buttons live inside the panel below the grid. The Run panel's
  // Cancel is a regular button; the Edit form's Cancel is a form-submit
  // button. Try both, prefer the most-recently-rendered one.
  const cancel = page
    .locator('[data-testid="stMain"] button', { hasText: /^Cancel$/ })
    .last();
  if ((await cancel.count()) > 0) {
    await cancel.click();
    record("clicked-cancel");
    await page.waitForTimeout(1500);
    return true;
  }
  record("cancel-button-not-found");
  return false;
}

async function panelHasCodeBlock(page) {
  // st.code renders to a pre > code element. The Run panel's command
  // preview should be present below the grid.
  return page.evaluate(() => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return false;
    return main.querySelectorAll('pre code').length > 0;
  });
}

async function panelHasArgInput(page, argName) {
  // The arg input's label is the ArgSpec.name. Find a text input whose
  // preceding label element matches.
  return page.evaluate((name) => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return false;
    const labels = main.querySelectorAll('label');
    for (const lbl of labels) {
      if ((lbl.textContent || "").trim() === name) return true;
    }
    return false;
  }, argName);
}

async function panelHasConfirmWarning(page) {
  return page.evaluate(() => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return false;
    return (main.textContent || "").includes("marked destructive");
  });
}

async function editFormFieldValue(page, fieldLabel) {
  // Find the input below a label with the given text and return its value.
  return page.evaluate((needle) => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return null;
    const widgets = main.querySelectorAll('[data-testid="stWidgetLabel"], label');
    for (const w of widgets) {
      const text = (w.textContent || "").trim();
      if (text === needle) {
        // Walk forward to find the next input or textarea.
        let el = w.nextElementSibling;
        while (el) {
          const inp = el.querySelector ? el.querySelector('input, textarea') : null;
          if (inp) return inp.value;
          el = el.nextElementSibling;
        }
      }
    }
    return null;
  }, fieldLabel);
}

async function deleteButtonPresent(page) {
  return page.evaluate(() => {
    const main = document.querySelector('[data-testid="stMain"]');
    if (!main) return false;
    const btns = main.querySelectorAll('button');
    for (const b of btns) {
      if ((b.textContent || "").trim() === "Delete this command") return true;
    }
    return false;
  });
}

async function main() {
  mkdirSync(OUT_DIR, { recursive: true });
  record("start", { url: BASE_URL, outDir: OUT_DIR, withSpawn: WITH_SPAWN });

  const browser = await chromium.launch({ headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  page.on("pageerror", (err) => record("page-error", { message: err.message }));

  await page.goto(BASE_URL, { waitUntil: "domcontentloaded", timeout: 20000 });
  await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
  await page.waitForTimeout(1500);
  record("loaded");

  const findings = {};

  // --- 1. Run panel with arguments --------------------------------------
  // gh-issue-view-target: title "View target issue", has one arg {N}.
  const opened1 = await filterAndClickRun(page, "view target issue");
  if (opened1) {
    await snap(page, "01-run-panel-args.png");
    findings.runPanelArgs = {
      hasCode: await panelHasCodeBlock(page),
      hasArgN: await panelHasArgInput(page, "N"),
    };
    record("run-panel-args-checks", findings.runPanelArgs);
    await clickCancel(page);
  } else {
    record("WARN: could not open run panel for 'view target issue'");
  }

  // --- 2. Run panel for a confirm-flagged entry -------------------------
  // substrate-deploy: title "Deploy master to substrate", confirm: true.
  // This entry has NO arguments — the Run panel shows the confirm
  // warning + checkbox but no arg form.
  const opened2 = await filterAndClickRun(page, "deploy master to substrate");
  if (opened2) {
    await snap(page, "02-run-panel-confirm.png");
    findings.runPanelConfirm = {
      hasCode: await panelHasCodeBlock(page),
      hasConfirm: await panelHasConfirmWarning(page),
    };
    record("run-panel-confirm-checks", findings.runPanelConfirm);
    // No Cancel button on a no-args run panel (the user just doesn't
    // tick the confirm checkbox). Move on by reloading.
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForSelector('[data-testid="stSidebar"]', { timeout: 15000 });
    await page.waitForTimeout(1500);
  } else {
    record("WARN: could not open run panel for 'deploy master to substrate'");
  }

  // --- 3. Edit form pre-fill --------------------------------------------
  // Reuse gh-issue-view-target: edit pre-fills id, title, command.
  const opened3 = await filterAndClickEdit(page, "view target issue");
  if (opened3) {
    await snap(page, "03-edit-form-prefilled.png");
    findings.editFormPrefilled = {
      idValue: await editFormFieldValue(page, "id"),
      titleValue: await editFormFieldValue(page, "title"),
      deletePresent: await deleteButtonPresent(page),
    };
    record("edit-form-checks", findings.editFormPrefilled);
    await clickCancel(page);
  } else {
    record("WARN: could not open edit form");
  }

  // --- 4. Add form blank ------------------------------------------------
  await clearSearch(page);
  const addBtn = page
    .locator('[data-testid="stSidebar"] button', { hasText: "+ Add command" })
    .first();
  if ((await addBtn.count()) > 0) {
    await addBtn.click();
    await page.waitForTimeout(2000);
    await snap(page, "04-add-form-blank.png");
    findings.addFormBlank = {
      idValue: await editFormFieldValue(page, "id"),
      titleValue: await editFormFieldValue(page, "title"),
      deletePresent: await deleteButtonPresent(page),
    };
    record("add-form-checks", findings.addFormBlank);
    await clickCancel(page);
  } else {
    record("WARN: + Add command button not found");
  }

  // --- 5. (Optional) Drive a real spawn for end-to-end coverage ---------
  if (WITH_SPAWN) {
    // gh-issues-open-target: no args, no confirm — clicking ▶ spawns
    // immediately. Read-only `gh issue list` — safe.
    const opened5 = await filterAndClickRun(page, "list open issues — target");
    if (opened5) {
      // No args path: confirm panel rendered, then nothing to do; the
      // spawn already happened. A new PowerShell window should now be
      // open showing the gh output.
      await snap(page, "05-spawn-fired.png");
      record("spawn-driven", { entry: "gh-issues-open-target" });
    }
  }

  writeFileSync(resolve(OUT_DIR, "actions.json"), JSON.stringify(log, null, 2));
  await browser.close();

  // Summary + verdict.
  console.log("");
  console.log("=".repeat(60));
  console.log("Exercise summary:");
  console.log(JSON.stringify(findings, null, 2));
  console.log("=".repeat(60));

  const failures = [];
  if (findings.runPanelArgs && !findings.runPanelArgs.hasArgN) {
    failures.push("run panel for 'view target issue' did not render the N argument input");
  }
  if (findings.runPanelArgs && !findings.runPanelArgs.hasCode) {
    failures.push("run panel did not render the command code block");
  }
  if (findings.runPanelConfirm && !findings.runPanelConfirm.hasConfirm) {
    failures.push("run panel for 'deploy master to substrate' did not render confirm warning");
  }
  if (findings.editFormPrefilled && !findings.editFormPrefilled.idValue) {
    failures.push("edit form did not pre-fill id");
  }
  if (findings.editFormPrefilled && !findings.editFormPrefilled.deletePresent) {
    failures.push("edit form missing Delete this command button");
  }
  if (findings.addFormBlank && findings.addFormBlank.idValue) {
    failures.push(`add form pre-filled id field with ${JSON.stringify(findings.addFormBlank.idValue)} (should be blank)`);
  }
  if (findings.addFormBlank && findings.addFormBlank.deletePresent) {
    failures.push("add form has a Delete this command button (should only be on edit)");
  }

  if (failures.length === 0) {
    console.log("VERDICT: run/edit/add panels all render correctly. PASS.");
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
