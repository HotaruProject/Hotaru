import assert from "node:assert/strict";
import { test } from "node:test";
import { chromium } from "playwright";
import { readBotFatherToken } from "../botfather.js";

const executablePath = process.env.HOTARU_TEST_CHROMIUM;

async function fixture(t, state) {
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(`
    <main>
      <button onclick="window.otherBot = true">@OtherBot</button>
      <button id="hotaru">@HotaruTestBot</button>
    </main>
    <script>
      const main = document.querySelector("main");
      document.querySelector("#hotaru").onclick = () => {
        main.innerHTML = '<button id="settings">Settings</button>';
        main.querySelector("#settings").onclick = () => {
          main.innerHTML = '<button id="serverless">Serverless</button>';
          main.querySelector("#serverless").onclick = () => {
            if ("${state}" === "denied") {
              main.innerHTML = '<button onclick="window.requested = true">Get access to Serverless</button>';
              return;
            }
            if ("${state}" === "enabled") {
              showCli();
              return;
            }
            main.innerHTML = '<button id="enable" role="switch" aria-checked="false">Turn on Serverless</button>';
            main.querySelector("#enable").onclick = () => {
              main.innerHTML = '<div role="dialog"><button id="confirm">Enable</button></div>';
              main.querySelector("#confirm").onclick = () => {
                window.enabled = true;
                showCli();
              };
            };
          };
        };
      };

      function showCli() {
        main.innerHTML = '<button id="cli">CLI Access</button>';
        main.querySelector("#cli").onclick = () => {
          main.innerHTML = '<button id="access">Access token</button><button onclick="window.rotated = true">Revoke token</button>';
          main.querySelector("#access").onclick = () => {
            main.innerHTML = '<input readonly value="app5678:synthetic_token-">';
          };
        };
      }
    </script>
  `);
  return page;
}

for (const state of ["enabled", "disabled"]) {
  test(`BotFather reads the existing token when Serverless is ${state}`, { skip: !executablePath }, async (t) => {
    const page = await fixture(t, state);
    assert.equal(await readBotFatherToken(page, "HotaruTestBot"), "app5678:synthetic_token-");
    assert.equal(await page.evaluate(() => Boolean(window.enabled)), state === "disabled");
    assert.equal(await page.evaluate(() => Boolean(window.rotated || window.otherBot)), false);
  });
}

test("BotFather access restrictions stop provisioning without selecting another bot", { skip: !executablePath }, async (t) => {
  const page = await fixture(t, "denied");
  await assert.rejects(readBotFatherToken(page, "HotaruTestBot"), /Serverless access unavailable/);
  assert.equal(await page.evaluate(() => Boolean(window.requested || window.otherBot)), false);
});
