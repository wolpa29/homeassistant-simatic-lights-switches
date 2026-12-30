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
    page.setDefaultTimeout(4000);
    const click = (id) => page.locator("#" + id).click();
    const confirm = () => page.waitForFunction(() => !document.getElementById("on").disabled);
    const send = async (id, count, bit) => {
      await click(id);
      await confirm();
      assert.equal(await text("#count"), String(count));
      assert.equal(await text("#bit"), bit);
    };
    for (const lang of ["de", "en"]) {
      const de = lang === "de";
      await page.goto("about:blank");
      await page.setViewportSize({ width: 980, height: 850 });
      await page.goto(pathToFileURL(resolve("docs/light-simulator.html")).href + (de ? "" : "#en"));
      assert.equal(await text("#ha"), de ? "Aus" : "Off");
      assert.equal(await text("#state"), de ? "Licht aus" : "Light off");
      const bit5 = "DB12.DBX3.5",
        bit6 = "DB12.DBX3.6";
      await send("off", 0, "—");
      await send("on", 1, bit5);
      assert.equal(await text("#feedback"), "1");
      assert.equal(await text("#ha"), de ? "Ein" : "On");
      assert.equal(await text("#state"), de ? "Licht an" : "Light on");
      await send("on", 1, bit5);
      if (process.env.PREVIEW)
        await page.locator("main").screenshot({
          path: resolve(process.env.PREVIEW, "light-simulator-" + lang + ".png"),
          animations: "disabled",
        });
      await send("off", 2, bit5);
      await click("wall");
      await send("on", 2, bit5);
      await click("separate");
      await send("off", 3, bit6);
      await send("off", 3, bit6);
      await send("on", 4, bit5);
      await page.locator("summary").click();
      await click("invert");
      assert.equal(await text("#feedback"), "0");
      assert.equal(await text("#ha"), de ? "Ein" : "On");
      await set("timeout", 0.1);
      await set("delay", 0.6);
      await click("off");
      await page.locator("#message.warn").waitFor();
      assert.match(await text("#message"), de ? /Zeit abgelaufen/ : /Timed out/);
      assert.equal(await text("#state"), de ? "Licht aus" : "Light off");
      assert.equal(await text("#ha"), de ? "Ein" : "On");
      assert(await page.isDisabled("#on"));
      assert(await page.isDisabled("#off"));
      await confirm();
      assert.match(await text("#message"), de ? /Fristablauf/ : /after the timeout/);
      assert.equal(await text("#ha"), de ? "Aus" : "Off");
      assert.equal(await text("#feedback"), "1");
      assert.equal(await text("#count"), "5");
      await set("timeout", 0);
      assert(await page.isDisabled("#on"));
      await set("timeout", 30.1);
      assert(await page.isDisabled("#off"));
      await set("timeout", 30);
      await set("delay", 0);
      await send("on", 6, bit5);
      await set("delay", 5.5);
      assert(await page.isDisabled("#on"));
      assert(await page.isVisible("#err"));
      for (const width of [320, 375, 700, 1100]) {
        await page.setViewportSize({ width, height: 820 });
        await fit();
        await click("single");
        await fit();
        await click("separate");
      }
      await set("delay", 0);
      await page.selectOption("#lang", de ? "en" : "de");
      assert.equal(await text("#state"), de ? "Light on" : "Licht an");
      assert.equal(await text("#count"), "6");
      await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
      await fit();
      await page.emulateMedia({ colorScheme: "light", reducedMotion: "no-preference" });
      console.log(
        "PASS",
        lang,
        "both pulse modes, repeat suppression, wall switch, inversion, late feedback, validation, layout and language change",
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
