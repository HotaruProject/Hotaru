import { pathToFileURL } from "node:url";
import { chromium } from "playwright";

const SERVERLESS_TOKEN = /(?<![A-Za-z0-9_-])app[0-9]+:[A-Za-z0-9_-]+(?![A-Za-z0-9_-])/;
const BOT_TOKEN = /(?<![A-Za-z0-9_:-])[0-9]{5,}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])/;
const USERNAME = /^[A-Za-z][A-Za-z0-9_]{1,28}bot$/i;
const CREATE_BOT = /^(Create (a )?(new )?bot|New bot)$/i;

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

async function pressMainButton(page, name) {
  return page.evaluate(({ source, flags }) => {
    const telegram = window.Telegram;
    const button = telegram?.WebApp?.MainButton;
    if (!button?.isVisible || !button.isActive || button.isProgressVisible
        || !new RegExp(source, flags).test(button.text) || !telegram.WebView?.receiveEvent) return false;
    telegram.WebView.receiveEvent("main_button_pressed", null);
    return true;
  }, { source: name.source, flags: name.flags });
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
    .or(page.getByPlaceholder(/^(?:(Bot )?(Username|User Name)|username_bot)$/i)).filter({ visible: true });
  const nameField = page.getByRole("textbox", { name: /^(Bot )?(Name|Display name)$/i })
    .or(page.getByPlaceholder(/^(Bot )?(Name|Display name)$/i)).filter({ visible: true });
  await nameField.fill(name);
  await usernameField.fill(username);
  const unavailable = page.getByText(/^(?:(?:This |Bot )?Username is|Username has already been|[\w]+ is) (?:unavailable|taken|occupied)[.!]?$|^(?:Sorry, )?this username is already taken[.!]?$/i)
    .filter({ visible: true });
  const available = control(page, new RegExp(`^${username} is available[.!]?$`, "i"));
  const action = /^(Create( (new )?bot)?|Done|Continue)$/i;
  const submit = page.getByRole("button", { name: action });
  const deadline = Date.now() + 8_000;
  while (Date.now() < deadline) {
    if (await unavailable.count()) return { unavailable: true };
    if (await press(submit) || (await available.count() && await pressMainButton(page, action))) {
      const token = await readToken(page, BOT_TOKEN, /^(Show )?(API Token|Bot Token|Token)$/i);
      return { username, token };
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error("BotFather create control unavailable");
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
    const modePath = await modeEntry.first().evaluate((element) => element.closest("a")?.href);
    await click(modeEntry);
    if (modePath) {
      await page.waitForURL(modePath, { timeout: 8_000 });
      const toggle = page.locator('[data-field="inline"]').filter({ visible: true });
      const field = page.locator('input[name="inph"]').filter({ visible: true });
      await toggle.waitFor({ timeout: 8_000 });
      if (!await field.count()) await click(toggle);
      await field.fill(placeholder);
      await click(page.getByRole("button", { name: /Inline Feedback/i }));
      await click(control(page, /^100%$/));
      await pressMainButton(page, /^(Save|Apply|Done)$/i);
      await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
      return true;
    }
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

export async function readBotFatherToken(page, username, requestAccess = false) {
  await selectBot(page, username);
  await openSection(page, /^Serverless$/i);

  const cli = control(page, /^CLI Access$/i);
  const enable = page.getByText(/^(Enable|Turn On)( Serverless)?$/i)
    .or(page.getByRole("switch", { checked: false }))
    .or(page.locator('[data-field="cloud"]').filter({ visible: true }));
  const unavailable = page.getByText(/^(Get|Request) access( to Serverless)?$/i);
  const waitlisted = control(page, /^You(?:'|’)re on the waitlist$/i);
  await cli.or(enable).or(unavailable).or(waitlisted).filter({ visible: true }).first().waitFor({ timeout: 8_000 });
  if (await waitlisted.count()) return { waitlisted: true };
  if (await unavailable.filter({ visible: true }).count()) {
    if (!requestAccess) return { accessRequired: true };
    await click(unavailable);
    const join = /^(Join (the )?Waitlist|Request Access|Apply)$/i;
    const dialog = page.getByRole("dialog").getByRole("button", { name: join });
    const deadline = Date.now() + 8_000;
    while (Date.now() < deadline) {
      if (await waitlisted.count()) return { waitlisted: true };
      if (requestAccess && (await press(dialog) || await pressMainButton(page, join))) requestAccess = false;
      await new Promise((resolve) => setTimeout(resolve, 150));
    }
    return { accessRequired: true };
  }
  if (!await press(cli)) {
    await press(enable);
    const confirm = page.getByRole("dialog").getByRole("button", { name: /^(Enable|Turn On)( Serverless)?$/i });
    await press(confirm);
    await cli.waitFor({ timeout: 8_000 });
    await press(cli);
  }

  return readToken(page, SERVERLESS_TOKEN, /^Access token$/i);
}

async function configureDirectLink(page, request) {
  const { username, destination, cover } = request;
  const url = new URL(destination);
  if (url.protocol !== "https:" || !url.hostname.endsWith(".trycloudflare.com")
      || url.username || url.password || url.port || url.search || url.hash || url.pathname !== "/") {
    throw new Error("Invalid Hotaru tunnel destination");
  }
  const link = `https://t.me/${username}/dashboard`;
  const linkText = new RegExp(`^(?:https://)?t\\.me/${username}/dashboard$`, "i");
  const existing = control(page, linkText);
  const create = control(page, /^Create Direct Link$/i);
  const field = page.locator('input[name="url"]').filter({ visible: true });

  await selectBot(page, username);
  await click(control(page, /^Mini Apps$/i));
  await existing.or(create).first().waitFor({ timeout: 8_000 });
  const editing = await press(existing);
  if (!editing) await click(create);
  await field.waitFor({ timeout: 8_000 });
  const previous = await field.inputValue();
  if (editing && previous === url.href) return link;
  if (editing && previous && !/^https:\/\/[a-z0-9-]+\.trycloudflare\.com\/?$/i.test(previous)) {
    throw new Error("The dashboard link belongs to a different Mini App");
  }
  await field.fill(url.href);
  if (!editing) {
    await page.locator('input[name="title"]').fill("Hotaru");
    await page.locator('textarea[name="description"]').fill("Hotaru dashboard");
    await page.locator('input[name="short_name"]').fill("dashboard");
    const photo = control(page, /^Set Photo or GIF$/i);
    if (cover && await photo.count()) {
      const chooser = page.waitForEvent("filechooser", { timeout: 5000 });
      await click(photo);
      await (await chooser).setFiles({ name: "Hotaru.jpg", mimeType: "image/jpeg", buffer: Buffer.from(cover, "base64") });
      await photo.first().waitFor({ state: "hidden", timeout: 15_000 });
    }
  }
  const action = editing ? /^(Save( Changes)?|Apply|Done)$/i : /^Create$/i;
  if (!await pressMainButton(page, action)) await click(page.getByRole("button", { name: action }));
  if (!editing) await page.locator('input[name="short_name"]').waitFor({ state: "hidden", timeout: 12_000 });
  await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});

  await page.goto(request.url, { waitUntil: "domcontentloaded" });
  await selectBot(page, username);
  await click(control(page, /^Mini Apps$/i));
  await click(existing);
  await field.waitFor({ timeout: 8_000 });
  if (await field.inputValue() !== url.href) throw new Error("BotFather did not save the dashboard URL");
  return link;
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
    case "serverless": return readBotFatherToken(page, username, request.requestAccess);
    case "dashboard": return configureDirectLink(page, request);
    default: throw new Error("Invalid BotFather operation");
  }
}

async function main() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const request = JSON.parse(input);
  const { url, executablePath } = request;
  const probe = request.operation === "probe";
  const target = probe ? null : new URL(url);
  if (!probe && (target.protocol !== "https:" || !new URLSearchParams(target.hash.slice(1)).get("tgWebAppData"))) {
    throw new Error("Invalid BotFather launch");
  }

  let browser;
  try {
    browser = await chromium.launch({ executablePath: executablePath || undefined });
  } catch {
    process.stdout.write(JSON.stringify({ browserUnavailable: true }));
    return;
  }
  try {
    const page = await browser.newPage({ viewport: { width: 420, height: 900 }, locale: "en-US" });
    if (probe) {
      process.stdout.write(JSON.stringify({ ready: true }));
      return;
    }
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
    try {
      await page.goto(target.href, { waitUntil: "domcontentloaded", timeout: 15_000 });
    } catch {
      process.stdout.write(JSON.stringify({ navigationFailed: true }));
      return;
    }
    const result = await performBotFatherOperation(page, request);
    process.stdout.write(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => { process.exitCode = 1; });
}
