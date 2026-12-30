// Copyright © 2026 Paul Wolfmajer
// SPDX-License-Identifier: GPL-3.0-only

// Run from the repository root with Playwright available. This test opens only
// the offline demo, in its own headless browser, and never opens Home Assistant.
const assert = require("node:assert/strict");
const { resolve } = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROMIUM_BIN,
  });
  try {
    const page = await browser.newPage({ offline: true, colorScheme: "light" });
    const errors = [];
    const remote = [];
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("request", (r) => {
      if (!r.url().startsWith("file:")) remote.push(r.url());
    });
    const text = (sel) => page.locator(sel).innerText();
    const set = (id, value) => page.locator("#" + id).fill(String(value));
    const fit = async () =>
      assert.equal(
        await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
        true,
      );
    for (const lang of ["de", "en"]) {
      await page.setViewportSize({ width: 980, height: 850 });
      await page.goto("about:blank");
      await page.goto(pathToFileURL(resolve("docs/simulator.html")).href + "#" + lang);
      assert.equal(await text("#total"), lang === "de" ? "30,706 s" : "30.706 s");
      assert.equal(await text("#percent"), lang === "de" ? "74 % offen" : "74% open");
      if (process.env.PREVIEW)
        await page.locator("main").screenshot({
          path: resolve(process.env.PREVIEW, "simulator-" + lang + ".png"),
        });
      await page.locator("summary").click();
      await set("start", 0);
      await set("goal", 100);
      await set("base", 0.25);
      await set("up", 50);
      await set("down", 48);
      await set("top", 1);
      assert.equal(await text("#total"), lang === "de" ? "50,75 s" : "50.75 s");
      await set("start", 100);
      await set("goal", 50);
      assert.equal(await text("#total"), lang === "de" ? "25,25 s" : "25.25 s");
      await page.click("#run");
      await page.waitForTimeout(140);
      await page.click("#run");
      assert.equal(await text("#caption"), lang === "de" ? "Gestoppt" : "Stopped");
      await set("goal", 100);
      assert(await page.isDisabled("#run"));
      await set("down", 1);
      await set("top", 0);
      await set("base", 0);
      await set("goal", 99);
      assert(await page.isDisabled("#run"));
      await set("goal", 0);
      await page.click("#run");
      await page.waitForFunction(() => document.querySelector("#blind").style.height === "100%");
      assert.equal(await text("#percent"), lang === "de" ? "0 % offen" : "0% open");
      await set("up", 0);
      assert(await page.isVisible("#err"));
      await set("up", 50);
      for (const width of [320, 375, 700, 1100]) {
        await page.setViewportSize({ width, height: 820 });
        await fit();
        await page.click("#external");
        await fit();
        await page.click("#timing");
      }
      await page.click("#external");
      assert.equal(await text("#percent"), lang === "de" ? "80 % offen" : "80% open");
      await set("closed", 0);
      assert(await page.isDisabled("#raw"));
      await set("closed", 82.5);
      await set("open", -2.5);
      await page.locator("#raw").evaluate((el) => {
        el.value = 40;
        el.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await set("height", 170);
      assert.match(await text("#metric"), /^85 cm/);
      assert.match(await text("#percent"), /^50/);
      await page.selectOption("#lang", lang === "de" ? "en" : "de");
      assert.equal(await text("#percent"), lang === "de" ? "50% open" : "50 % offen");
      await page.emulateMedia({ colorScheme: "dark" });
      await fit();
      await page.emulateMedia({ colorScheme: "light" });
      console.log(
        "PASS",
        lang,
        "layout, times, delays, animation, stop, inversion, validation and language change",
      );
    }
    assert.deepEqual(errors, []);
    assert.deepEqual(remote, []);
    console.log("PASS no remote requests or JavaScript errors");
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
