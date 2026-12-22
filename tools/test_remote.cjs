// Run from the repository root with Chrome and playwright-core available. All HTTP requests use local fixtures.
const { chromium } = require("playwright-core"),
  assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    await Promise.all(
      ["en-US", "zh-TW"].map(async (locale) => {
        const en = locale === "en-US",
          width = en ? 393 : 1280;
        const ctx = await browser.newContext({
          locale,
          viewport: { width, height: en ? 852 : 900 },
          hasTouch: en,
        });
        const page = await ctx.newPage(),
          errors = [],
          writes = [];
        page.setDefaultTimeout(5000);
        page.on("pageerror", (e) => {
          console.error(e);
          errors.push(e.message);
        });
        let ready = true;
        await page.route("**/*", (r) => {
          const req = r.request(),
            u = new URL(req.url()),
            p = u.pathname;
          if (req.method() !== "GET") writes.push(p);
          if (p.startsWith("/ui_web/")) return r.fulfill({ path: "src" + p });
          const data = p.endsWith("usb-urb")
            ? { boot_audio: "l3_ready", d90se_detected: ready, active_cap: 1, supported: false }
            : { logged_in: false, playing: false, session_settings: 1 };
          return r.fulfill({
            json: data,
            headers: {
              "X-Srova-Playback-Epoch": "test",
              "X-Srova-Playback-Revision": "1",
              "X-Srova-Playback-Seek-Revision": "1",
            },
          });
        });
        const q = (s) => page.locator(s),
          click = (s) => (en ? q(s).tap() : q(s).click()),
          read = (s) => q(s).innerText(),
          visible = (s) => q(s).waitFor({ state: "visible" });
        await page.goto("http://localhost/ui_web/next/index.html");
        const warn = ".srovaVolumeSafetyButton",
          sel = ".ns-language",
          gear = ".ns-gear";
        assert.match(await read("#warning-title"), en ? /hardware volume/ : /硬體音量/);
        assert(await q(warn).isDisabled());
        await q("#srovaVolumeSafetyModal input").check();
        await q(warn).click({ timeout: 15000 });
        async function check(lang) {
          const english = lang === "en";
          await visible(gear);
          await click(gear);
          await visible(sel);
          assert.equal(await q(sel).inputValue(), lang);
          assert.equal(await read("#ns-heading"), english ? "Settings" : "設定");
          await q('.ns-boot[data-mode="l3_ready"]').waitFor({ state: "attached" });
          assert(await q(".ns-boot").isHidden());
          const content = await read("body");
          if (english) {
            assert(!/\p{Script=Han}/u.test(content.replace("繁體中文", "")), content);
            assert.match(content, /L3 ready/);
          }
          const overflow = await q(".ns-dialog").evaluate((el) => el.scrollWidth - el.clientWidth);
          assert(overflow < 2, "overflow " + overflow);
          assert.equal(await q(".ns-device").getAttribute("aria-describedby"), null);
          assert.equal(
            await page.evaluate(() => tidalSelectionNotice({ trackId: "1", reason: "decode" }, null)),
            english ? "#1 Decoding failed" : "#1 解碼失敗",
          );
        }
        await check(en ? "en" : "zh-Hant");
        async function switchTo(lang) {
          await Promise.all([page.waitForEvent("load"), q(sel).selectOption(lang)]);
          await check(lang);
        }
        await switchTo(en ? "zh-Hant" : "en");
        await page.reload();
        await check(en ? "zh-Hant" : "en");
        await switchTo(en ? "en" : "zh-Hant");
        await click(".ns-path");
        await visible(".ns-signal");
        if (en) assert(!/\p{Script=Han}/u.test(await read("body")), await read("body"));
        await click(".ns-close");
        ready = false;
        await click(gear);
        await visible(".ns-boot");
        assert.equal(await read(".ns-boot"), en ? "Unverified" : "未驗證");
        assert.equal(await q(".ns-device").getAttribute("aria-describedby"), "ns-boot");
        assert.deepEqual(errors, []);
        assert.deepEqual(writes, []);
        console.log(locale, width, "PASS", browser.version());
        await ctx.close();
      }),
    );
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
