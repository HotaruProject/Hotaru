import assert from "node:assert/strict";
import { test } from "node:test";
import { chromium } from "playwright";
import { performBotFatherOperation, readBotFatherToken } from "../botfather.js";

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

async function openFixture(t, html) {
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(html);
  return page;
}

test("BotFather creates and validates a named bot from the empty account", { skip: !executablePath }, async (t) => {
  const page = await openFixture(t, `
    <main>
      <p>No bots yet</p><button id="open">Create New Bot</button>
    </main>
    <script>
      const main = document.querySelector("main");
      document.querySelector("#open").onclick = () => {
        main.innerHTML = '<form><label>Bot Name<input name="name"></label><label>Bot Username<input name="username"></label><button>Create Bot</button></form>';
        main.querySelector("form").onsubmit = (event) => {
          event.preventDefault();
          window.created = Object.fromEntries(new FormData(event.target));
          main.innerHTML = '<output>123456789:synthetic_bot_token_123456</output>';
        };
      };
    </script>
  `);
  const result = await performBotFatherOperation(page, {
    operation: "create", username: "HotaruFixtureBot", name: "Hotaru",
  });
  assert.deepEqual(result, { username: "HotaruFixtureBot", token: "123456789:synthetic_bot_token_123456" });
  assert.deepEqual(await page.evaluate(() => window.created), { name: "Hotaru", username: "HotaruFixtureBot" });
});

test("recovery and interrupted creation select only the existing bot", { skip: !executablePath }, async (t) => {
  const page = await openFixture(t, `
    <main>
      <button onclick="window.other = true">@OtherBot</button>
      <button id="hotaru">@HotaruFixtureBot</button>
      <button onclick="window.created = true">Create New Bot</button>
    </main>
    <script>
      document.querySelector("#hotaru").onclick = () => {
        document.querySelector("main").innerHTML =
          '<input readonly value="123456789:synthetic_bot_token_123456"><button onclick="window.rotated = true">Revoke Token</button>';
      };
    </script>
  `);
  assert.equal(await performBotFatherOperation(page, { operation: "recover", username: "MissingBot" }), null);
  const result = await performBotFatherOperation(page, { operation: "create", username: "HotaruFixtureBot" });
  assert.equal(result.username, "HotaruFixtureBot");
  assert.equal(await page.evaluate(() => Boolean(window.created || window.other || window.rotated)), false);
});

for (const enabled of [true, false]) {
  test(`inline setup preserves the enabled state and full feedback from ${enabled}`, { skip: !executablePath }, async (t) => {
    const page = await openFixture(t, `
      <main><button id="hotaru">@HotaruFixtureBot</button></main>
      <script>
        const main = document.querySelector("main");
        document.querySelector("#hotaru").onclick = () => {
          main.innerHTML = '<button id="settings">Bot Settings</button>';
          main.querySelector("#settings").onclick = () => {
            main.innerHTML = '<button role="switch" aria-checked="${enabled}" id="toggle">Inline Mode</button><input aria-label="Inline Placeholder"><button id="feedback">Inline Feedback</button>';
            main.querySelector("#toggle").onclick = (event) => {
              const checked = event.target.getAttribute("aria-checked") === "true";
              window.toggles = (window.toggles || 0) + 1;
              event.target.setAttribute("aria-checked", String(!checked));
            };
            main.querySelector("#feedback").onclick = () => {
              window.checked = main.querySelector("#toggle").getAttribute("aria-checked");
              window.placeholder = main.querySelector("input").value;
              main.innerHTML = '<button onclick="window.feedback = 100">100%</button>';
            };
          };
        };
      </script>
    `);
    assert.equal(await performBotFatherOperation(page, {
      operation: "inline", username: "HotaruFixtureBot", placeholder: "hotaru:~$",
    }), true);
    assert.deepEqual(await page.evaluate(() => [window.toggles || 0, window.checked, window.placeholder, window.feedback]), [
      enabled ? 0 : 1, "true", "hotaru:~$", 100,
    ]);
  });
}

test("profile upload selects the description photo control", { skip: !executablePath }, async (t) => {
  const page = await openFixture(t, `
    <main><button id="hotaru">@HotaruFixtureBot</button></main>
    <script>
      const main = document.querySelector("main");
      document.querySelector("#hotaru").onclick = () => {
        main.innerHTML = '<button id="edit">Edit Bot</button>';
        main.querySelector("#edit").onclick = () => {
          main.innerHTML = '<label>Description Picture<input type="file"></label><button onclick="window.saved = true">Save</button>';
          main.querySelector("input").onchange = (event) => { window.uploaded = event.target.files[0].name; };
        };
      };
    </script>
  `);
  assert.equal(await performBotFatherOperation(page, {
    operation: "photo", username: "HotaruFixtureBot", photo: "banner", image: "YWJjZA==",
  }), true);
  assert.deepEqual(await page.evaluate(() => [window.uploaded, window.saved]), ["hotaru.png", true]);
});

test("profile editor updates the requested description", { skip: !executablePath }, async (t) => {
  const page = await openFixture(t, `
    <main><button id="hotaru">@HotaruFixtureBot</button></main>
    <script>
      const main = document.querySelector("main");
      document.querySelector("#hotaru").onclick = () => {
        main.innerHTML = '<button id="edit">Edit Bot</button>';
        main.querySelector("#edit").onclick = () => {
          main.innerHTML = '<button id="description">Description</button>';
          main.querySelector("#description").onclick = () => {
            main.innerHTML = '<textarea aria-label="Description"></textarea><button id="save">Save</button>';
            main.querySelector("#save").onclick = () => {
              window.description = main.querySelector("textarea").value;
            };
          };
        };
      };
    </script>
  `);
  assert.equal(await performBotFatherOperation(page, {
    operation: "profile", username: "HotaruFixtureBot", field: "description", text: "Hotaru dashboard",
  }), true);
  assert.equal(await page.evaluate(() => window.description), "Hotaru dashboard");
});
