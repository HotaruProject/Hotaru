import { pathToFileURL } from "node:url";
import { chromium } from "playwright";

const SERVERLESS_TOKEN = /(?<![A-Za-z0-9_-])app[0-9]+:[A-Za-z0-9_-]+(?![A-Za-z0-9_-])/;
const BOT_TOKEN = /(?<![A-Za-z0-9_:-])[0-9]{5,}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])/;
const USERNAME = /^[A-Za-z][A-Za-z0-9_]{1,28}bot$/i;
const CREATE_BOT = /^(Create (a |new )?bot|New bot)$/i;

function control(page, name) {
  return page.getByText(name).filter({ visible: true });
}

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

async function click(locator) {
  await locator.first().waitFor({ timeout: 8_000 });
  if (!await press(locator)) throw new Error("BotFather control unavailable");
}

function botLink(page, username) {
  return page.getByText(new RegExp(`^@?${username}$`, "i")).filter({ visible: true });
}

async function selectBot(page, username) {
  if (!USERNAME.test(username)) throw new Error("Invalid bot username");
  await click(botLink(page, username));
}

async function openSection(page, name, menu = /^Settings$|^Bot Settings$/i) {
  const section = control(page, name);
  const settings = control(page, menu);
  await section.or(settings).first().waitFor({ timeout: 8_000 });
  if (!await press(section)) {
    await click(settings);
    await click(section);
  }
}

async function displayedToken(page, pattern) {
  return page.evaluate((source) => {
    const values = [document.body.innerText, window.hotaruClipboard];
    for (const input of document.querySelectorAll("input, textarea")) {
      if (input.getClientRects().length && input.type !== "hidden") values.push(input.value);
    }
    const tokens = new Set(values.flatMap((value) => String(value || "").match(new RegExp(source, "g")) || []));
    return tokens.size === 1 ? [...tokens][0] : null;
  }, pattern.source);
}

async function readToken(page, pattern, action) {
  const deadline = Date.now() + 8_000;
  let opened = false;
  let copied = false;
  while (Date.now() < deadline) {
    const token = await displayedToken(page, pattern);
    if (token) return token;
    if (!opened) opened = await press(control(page, action));
    if (!copied) copied = await press(page.getByRole("button", { name: /^(Copy|Copy access token|Copy token|Copy API token)$/i }));
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error("BotFather did not expose a token");
}

async function findBot(page, username) {
  const target = username
    ? botLink(page, username)
    : page.getByText(/^@?hotaru_[A-Za-z0-9_]*bot$/i).filter({ visible: true });
  const listed = page.getByText(/^@[A-Za-z][A-Za-z0-9_]{1,28}bot$/i).filter({ visible: true });
  const empty = control(page, /^(No bots( yet)?|Create your first bot|You (don't|do not) have any bots[.!]?)$/i);
  await target.or(listed).or(empty).first().waitFor({ timeout: 10_000 });
  const count = await target.count();
  if (count === 0) return null;
  if (count !== 1) throw new Error("Ambiguous BotFather bot");
  const name = (await target.innerText()).trim().replace(/^@/, "");
  await selectBot(page, name);
  return { username: name, token: await readToken(page, BOT_TOKEN, /^(Show )?(API Token|Bot Token|Token)$/i) };
}

async function createBot(page, username, name) {
  const existing = await findBot(page, username);
  if (existing) return existing;

  await click(control(page, CREATE_BOT));
  const usernameField = page.getByRole("textbox", { name: /^(Bot )?(Username|User Name)$/i })
    .or(page.getByPlaceholder(/^(Bot )?(Username|User Name)$/i)).filter({ visible: true });
  const nameField = page.getByRole("textbox", { name: /^(Bot )?(Name|Display name)$/i })
    .or(page.getByPlaceholder(/^(Bot )?(Name|Display name)$/i)).filter({ visible: true });
  await nameField.fill(name);
  await usernameField.fill(username);
  const unavailable = page.getByText(/^(?:(?:This |Bot )?Username is|Username has already been) (?:unavailable|taken|occupied)[.!]?$/i)
    .filter({ visible: true });
  const submit = page.getByRole("button", { name: /^(Create( (new )?bot)?|Done|Continue)$/i }).filter({ visible: true });
  await submit.or(unavailable).first().waitFor({ timeout: 8_000 });
  if (await unavailable.count()) return { unavailable: true };
  await click(submit);
  const token = await readToken(page, BOT_TOKEN, /^(Show )?(API Token|Bot Token|Token)$/i);
  return { username, token };
}

async function configureInline(page, username, placeholder) {
  await selectBot(page, username);
  const mode = /^Inline Mode$/i;
  const settings = control(page, /^Settings$|^Bot Settings$/i);
  const inlineSwitch = page.getByRole("switch", { name: mode })
    .or(page.getByRole("checkbox", { name: mode })).filter({ visible: true });
  const modeEntry = control(page, mode);
  await modeEntry.or(inlineSwitch).or(settings).first().waitFor({ timeout: 8_000 });
  if (!await modeEntry.or(inlineSwitch).count()) await click(settings);

  if (await inlineSwitch.count()) {
    if (!await inlineSwitch.isChecked()) await click(inlineSwitch);
  } else {
    await click(modeEntry);
    const enabled = await press(page.getByRole("switch", { checked: false, name: /^(Inline Mode|Enable Inline Mode)?$/i }));
    if (!enabled && !await press(control(page, /^Enable Inline Mode$/i))) {
      const active = page.getByRole("switch", { checked: true, name: /^(Inline Mode|Enable Inline Mode)?$/i })
        .or(control(page, /^(Disable Inline Mode|(Edit )?(Inline )?(Query )?Placeholder)$/i));
      if (!await active.filter({ visible: true }).count()) throw new Error("BotFather inline mode unavailable");
    }
  }
  await press(page.getByRole("dialog").getByRole("button", { name: /^Enable( Inline Mode)?$/i }));

  const label = /^(Edit )?(Inline )?(Query )?Placeholder$/i;
  const field = page.getByRole("textbox", { name: label }).or(page.getByPlaceholder(label))
    .filter({ visible: true });
  if (!await field.count()) await press(control(page, label));
  if (await field.count()) {
    await field.fill(placeholder);
    await press(page.getByRole("button", { name: /^(Save|Done)$/i }));
  }

  const feedback = control(page, /^Inline Feedback$/i);
  if (!await feedback.count()) await press(control(page, /^(Back|Bot Settings)$/i));
  await click(feedback);
  const fullFeedback = control(page, /^((Enabled|On)\s*\()?100%\)?$/i);
  const slider = page.getByRole("slider").filter({ visible: true });
  await fullFeedback.or(slider).first().waitFor({ timeout: 8_000 });
  if (!await press(fullFeedback)) {
    await slider.press("End");
  }
  await press(page.getByRole("button", { name: /^(Save|Done)$/i }));
  await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
  return true;
}

async function updateProfile(page, username, field, text) {
  await selectBot(page, username);
  const label = field === "about"
    ? /^(Edit )?(About( Text)?|Short Description)$/i
    : /^(Edit )?(Bot )?Description$/i;
  const entry = control(page, label);
  const editor = control(page, /^(Edit Bot|Edit Profile|Edit Info|Edit)$/i);
  const input = page.getByRole("textbox", { name: label }).or(page.getByPlaceholder(label)).filter({ visible: true });
  await entry.or(editor).or(input).first().waitFor({ timeout: 8_000 });
  if (!await input.count() && !await entry.count()) await click(editor);
  if (!await input.count()) await click(entry);
  await input.fill(text);
  await click(page.getByRole("button", { name: /^(Save|Done|Apply)$/i }));
  await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
  return true;
}

async function uploadPhoto(page, username, photo, image) {
  await selectBot(page, username);
  const label = photo === "avatar"
    ? /^(Edit |Change |Set )?(Bot |Profile )(Photo|Picture|Avatar)$/i
    : /^(Edit |Change |Set )?(Bot )?(Description (Photo|Picture|Image)|Banner)$/i;
  const edit = /^(Edit Bot|Edit Profile|Edit Info|Edit)$/i;
  const entry = control(page, label);
  const editor = control(page, edit);
  await entry.or(editor).first().waitFor({ timeout: 8_000 });
  if (!await entry.count()) await click(editor);
  const data = { name: "hotaru.png", mimeType: "image/png", buffer: Buffer.from(image, "base64") };
  const chooser = page.waitForEvent("filechooser", { timeout: 3500 }).catch(() => null);
  const section = await press(entry);
  const upload = section ? await chooser : null;
  if (upload) {
    await upload.setFiles(data);
  } else {
    const input = page.locator('input[type="file"]');
    if (await input.count() !== 1) throw new Error("BotFather upload unavailable");
    await input.setInputFiles(data);
  }
  await press(page.getByRole("button", { name: /^(Apply|Save|Done|Upload)$/i }));
  await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
  return true;
}

export async function readBotFatherToken(page, username) {
  await selectBot(page, username);
  await openSection(page, /^Serverless$/i);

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

  return readToken(page, SERVERLESS_TOKEN, /^Access token$/i);
}

export async function performBotFatherOperation(page, request) {
  const { operation, username } = request;
  if ((username || operation !== "recover") && !USERNAME.test(username)) {
    throw new Error("Invalid bot username");
  }
  switch (operation) {
    case "recover": return findBot(page, username);
    case "create": return createBot(page, username, request.name);
    case "inline": return configureInline(page, username, request.placeholder);
    case "profile":
      if (!["about", "description"].includes(request.field)) throw new Error("Invalid BotFather profile field");
      return updateProfile(page, username, request.field, request.text);
    case "photo":
      if (!["avatar", "banner"].includes(request.photo)) throw new Error("Invalid BotFather photo");
      return uploadPhoto(page, username, request.photo, request.image);
    case "serverless": return readBotFatherToken(page, username);
    default: throw new Error("Invalid BotFather operation");
  }
}

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const request = JSON.parse(input);
  const { url, executablePath } = request;
  const target = new URL(url);
  if (target.protocol !== "https:" || !new URLSearchParams(target.hash.slice(1)).get("tgWebAppData")) {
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
    const result = await performBotFatherOperation(page, request);
    process.stdout.write(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => { process.exitCode = 1; });
}
