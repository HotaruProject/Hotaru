import { pathToFileURL } from "node:url";
import { chromium } from "playwright";

const TOKEN = /(?<![A-Za-z0-9_-])app[0-9]+:[A-Za-z0-9_-]+(?![A-Za-z0-9_-])/;

async function press(locator) {
  locator = locator.filter({ visible: true });
  const count = await locator.count();
  if (count === 0) return false;
  if (count !== 1) throw new Error("Ambiguous BotFather control");
  const item = locator.first();
  if (!await item.isEnabled()) return false;
  await item.click({ timeout: 3500 });
  return true;
}

async function displayedToken(page) {
  return page.evaluate((pattern) => {
    const values = [document.body.innerText, window.hotaruClipboard];
    for (const input of document.querySelectorAll("input, textarea")) {
      if (input.getClientRects().length && input.type !== "hidden") values.push(input.value);
    }
    const tokens = new Set(values.flatMap((value) => String(value || "").match(new RegExp(pattern, "g")) || []));
    return tokens.size === 1 ? [...tokens][0] : null;
  }, TOKEN.source);
}

export async function readBotFatherToken(page, username) {
  const target = page.getByText(new RegExp(`^@?${username}$`, "i"));
  await target.waitFor({ timeout: 10_000 });
  if (!await press(target)) throw new Error("BotFather bot unavailable");

  const serverless = page.getByText(/^Serverless$/i);
  const settings = page.getByText(/^Settings$|^Bot Settings$/);
  await serverless.or(settings).filter({ visible: true }).first().waitFor({ timeout: 8_000 });
  if (!await press(serverless)) {
    await press(settings);
    await serverless.waitFor({ timeout: 8_000 });
    await press(serverless);
  }

  const cli = page.getByText(/^CLI Access$/i);
  const enable = page.getByText(/^(Enable|Turn On)( Serverless)?$/i)
    .or(page.getByRole("switch", { checked: false }));
  const unavailable = page.getByText(/^(Get|Request) access( to Serverless)?$/i);
  await cli.or(enable).or(unavailable).filter({ visible: true }).first().waitFor({ timeout: 8_000 });
  if (await unavailable.filter({ visible: true }).count()) throw new Error("Serverless access unavailable");
  if (!await press(cli)) {
    await press(enable);
    const confirm = page.getByRole("dialog").getByRole("button", { name: /^(Enable|Turn On)( Serverless)?$/i });
    await press(confirm);
    await cli.waitFor({ timeout: 8_000 });
    await press(cli);
  }

  const access = page.getByText(/^Access token$/i);
  const deadline = Date.now() + 8_000;
  let opened = false;
  let copied = false;
  while (Date.now() < deadline) {
    const token = await displayedToken(page);
    if (token) return token;
    if (!opened) opened = await press(access);
    if (!copied) copied = await press(page.getByRole("button", { name: /^(Copy|Copy access token|Copy token)$/i }));
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error("BotFather did not expose a CLI access token");
}

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const { url, username, executablePath } = JSON.parse(input);
  const target = new URL(url);
  if (target.protocol !== "https:" || !/^[A-Za-z0-9_]{5,32}$/.test(username)
      || !new URLSearchParams(target.hash.slice(1)).get("tgWebAppData")) {
    throw new Error("Invalid BotFather launch");
  }

  const browser = await chromium.launch({ executablePath: executablePath || undefined });
  try {
    const page = await browser.newPage({ viewport: { width: 420, height: 900 }, locale: "en-US" });
    await page.route("**/*", (route) => {
      const request = route.request();
      return request.isNavigationRequest() && request.frame() === page.mainFrame()
        && new URL(request.url()).origin !== target.origin ? route.abort() : route.continue();
    });
    await page.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText: async (value) => { window.hotaruClipboard = String(value); } },
      });
    });
    await page.goto(target.href, { waitUntil: "domcontentloaded", timeout: 15_000 });
    const token = await readBotFatherToken(page, username);
    process.stdout.write(token);
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => { process.exitCode = 1; });
}
