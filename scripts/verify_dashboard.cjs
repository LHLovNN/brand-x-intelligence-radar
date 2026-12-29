const fs = require("fs");
const http = require("http");
const path = require("path");
let chromium;
try {
  ({ chromium } = require("playwright"));
} catch (error) {
  console.error("Playwright is not installed. Install it before running browser verification.");
  process.exit(1);
}

const root = path.resolve(__dirname, "..");
const publicDir = path.join(root, "public");
const outDir = path.join(root, "qa-artifacts", "screenshots");
const localBrowserCandidates = [
  process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE,
].filter(Boolean);
const HISTORICAL_FIXTURE_DATE = "2026-10-20";

function loadPublicJson(relativePath) {
  return JSON.parse(fs.readFileSync(path.join(root, "public", relativePath), "utf8"));
}

function historicalFixtureQuery(kind) {
  const fixture = loadPublicJson(`dashboard-data/dt-digests/daily/${kind}/${HISTORICAL_FIXTURE_DATE}.json`);
  for (const section of fixture.sections || []) {
    for (const item of section.items || []) {
      const title = String(item.title || "").replace(/\s+/g, " ").trim();
      if (title.length >= 6) return title;
      const summary = String(item.summary || "").replace(/\s+/g, " ").trim();
      if (summary.length >= 8) return summary.slice(0, 28);
    }
  }
  throw new Error(`No historical fixture text found for ${kind}:${HISTORICAL_FIXTURE_DATE}`);
}

function isIgnorableConsoleError(text) {
  return /^Failed to load resource: the server responded with a status of (?:403|404|503)/i.test(String(text || ""));
}

function localBrowserExecutable() {
  return localBrowserCandidates.find((candidate) => fs.existsSync(candidate));
}

function startStaticServer() {
  const contentTypes = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
  };
  const server = http.createServer((request, response) => {
    const requestUrl = new URL(request.url || "/", "http://127.0.0.1");
    const relative = decodeURIComponent(requestUrl.pathname === "/" ? "index.html" : requestUrl.pathname.slice(1));
    const filePath = path.resolve(publicDir, relative);
    if (filePath !== publicDir && !filePath.startsWith(`${publicDir}${path.sep}`)) {
      response.writeHead(403).end("Forbidden");
      return;
    }
    if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
      response.writeHead(404).end("Not found");
      return;
    }
    response.writeHead(200, {
      "content-type": contentTypes[path.extname(filePath).toLowerCase()] || "application/octet-stream",
      "cache-control": "no-store",
    });
    fs.createReadStream(filePath).pipe(response);
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      resolve({ server, origin: `http://127.0.0.1:${address.port}` });
    });
  });
}

async function main() {
  fs.mkdirSync(outDir, { recursive: true });
  let server = null;
  let browser = null;
  try {
    const started = await startStaticServer();
    server = started.server;
    const origin = started.origin;
    const executablePath = localBrowserExecutable();
    browser = await chromium.launch(executablePath ? { executablePath } : {});
    const page = await browser.newPage({ viewport: { width: 1440, height: 1100 } });
    const errors = [];
    const requestedPaths = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => requestedPaths.push(new URL(request.url()).pathname));
  page.on("response", (response) => {
    if (response.status() !== 403) return;
    const responseUrl = new URL(response.url());
    if (responseUrl.origin === origin) errors.push(`Local dashboard resource returned 403: ${responseUrl.pathname}`);
  });
  page.on("console", (message) => {
    const text = message.text();
    const messageUrl = message.location()?.url || "";
    let isExternalNetworkError = false;
    if (message.type() === "error" && /^Failed to load resource: net::ERR_/i.test(text) && messageUrl) {
      try {
        isExternalNetworkError = new URL(messageUrl).origin !== origin;
      } catch {
        isExternalNetworkError = false;
      }
    }
    if (message.type() === "error" && !isIgnorableConsoleError(text) && !isExternalNetworkError) errors.push(text);
  });

  let xiaohongshuIndexAttempts = 0;
  await page.route("**/dashboard-data/platform-trends/xiaohongshu/index.json", async (route) => {
    xiaohongshuIndexAttempts += 1;
    if (xiaohongshuIndexAttempts <= 2) {
      await route.fulfill({ status: 503, contentType: "application/json", body: "{}" });
      return;
    }
    await route.continue();
  });

  await page.goto(origin, { waitUntil: "domcontentloaded" });
  await page.waitForSelector(".diting-digest-feed", { timeout: 5000 });
  await page.waitForSelector(".diting-card", { timeout: 5000 });
  await page.waitForSelector('[data-route="aiDaily"].active', { timeout: 5000 });
  if ((await page.evaluate(() => window.location.hash)) !== "#/diting/ai-daily") {
    throw new Error(`Expected AI daily as the default route, got ${await page.evaluate(() => window.location.hash)}`);
  }
  const platformNavOrder = (await page.locator('[data-nav-group="platform"] .nav-children a').allTextContents())
    .map((text) => text.trim());
  if (platformNavOrder.join("|") !== "AI日报|TG日报|小红书") {
    throw new Error(`Unexpected platform navigation order: ${platformNavOrder.join("|")}`);
  }
  if (!(await page.locator('[data-nav-group="monitor"].is-collapsed').count())) {
    throw new Error("Brand monitoring navigation should be collapsed by default");
  }
  if ((await page.locator('[data-nav-toggle="monitor"]').getAttribute("aria-expanded")) !== "false") {
    throw new Error("Brand monitoring toggle should report aria-expanded=false by default");
  }
  if (xiaohongshuIndexAttempts !== 0) {
    throw new Error(`Default AI daily route loaded Xiaohongshu data eagerly (${xiaohongshuIndexAttempts} requests)`);
  }
  if (requestedPaths.some((value) => /dashboard-data\/(?:daily\/latest|latest|competitor|source-status)\.json$/.test(value))) {
    throw new Error("Default AI daily route loaded brand-monitoring data eagerly");
  }
  await page.screenshot({ path: path.join(outDir, "ai-daily-default.png"), fullPage: true });

  if (requestedPaths.some((value) => value.includes("/dashboard-data/dt-digests/search/"))) {
    throw new Error("Default AI daily route loaded the history search index eagerly");
  }
  const aiHistoryQuery = historicalFixtureQuery("ai");
  await page.click('[data-dt-history-toggle="ai"]');
  await page.waitForSelector('[data-dt-history-panel="ai"]', { timeout: 5000 });
  const aiHistoryInput = page.locator('[data-dt-history-input="ai"]');
  await aiHistoryInput.fill(aiHistoryQuery);
  await aiHistoryInput.press("Enter");
  const aiHistoryResult = page.locator(`[data-dt-history-results="ai"] [data-dt-history-jump][data-dt-history-date="${HISTORICAL_FIXTURE_DATE}"]`);
  await aiHistoryResult.waitFor({ state: "visible", timeout: 15000 });
  if (!requestedPaths.some((value) => value.includes("/dashboard-data/dt-digests/search/ai/"))) {
    throw new Error("AI history search did not load search shards");
  }
  const aiHistoryFacetCount = await page.locator('[data-dt-history-facet="ai"] option').count();
  if (aiHistoryFacetCount <= 1) throw new Error("AI history search did not expose section facets");
  await page.screenshot({ path: path.join(outDir, "diting-history-search.png"), fullPage: true });
  await aiHistoryResult.click();
  await page.waitForSelector(".diting-card.search-target", { timeout: 5000 });

  await page.click('a[href="#/platform/xiaohongshu"]');
  await page.waitForSelector(".page-hero", { timeout: 5000 });
  await page.waitForSelector(".featured-date-group", { timeout: 5000 });
  await page.waitForSelector('[data-route="xiaohongshu"].active', { timeout: 5000 });
  if (xiaohongshuIndexAttempts !== 3) throw new Error(`Expected 3 Xiaohongshu index attempts, got ${xiaohongshuIndexAttempts}`);
  if (requestedPaths.some((value) => /dashboard-data\/(?:daily\/latest|latest|competitor|source-status)\.json$/.test(value))) {
    throw new Error("Xiaohongshu route loaded brand-monitoring data eagerly");
  }
  await page.screenshot({ path: path.join(outDir, "xiaohongshu-default.png"), fullPage: true });
  await page.unroute("**/dashboard-data/platform-trends/xiaohongshu/index.json");

  const contextButton = page.locator("[data-conversation-context]").first();
  if (!(await contextButton.count())) throw new Error("No Xiaohongshu conversation context found for lazy-load QA");
  let failContextLoads = true;
  let contextRequests = 0;
  await page.route("**/dashboard-data/lazy/conversations/*.json", async (route) => {
    contextRequests += 1;
    if (failContextLoads) {
      await route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
      return;
    }
    await route.continue();
  });
  await contextButton.click();
  await page.waitForSelector("[data-drawer-retry]", { timeout: 5000 });
  if (contextRequests !== 3) throw new Error(`Expected 3 failed context attempts, got ${contextRequests}`);
  failContextLoads = false;
  await page.click("[data-drawer-retry]");
  await page.waitForSelector(".conversation-post", { timeout: 5000 });
  await page.click(".conversation-drawer-close");

  await page.click('[data-nav-toggle="monitor"]');
  await page.waitForSelector('[data-nav-group="monitor"]:not(.is-collapsed)', { timeout: 5000 });
  await page.click('a[href="#/overview"]');
  await page.waitForSelector(".page-hero", { timeout: 5000 });
  await page.waitForSelector(".featured-date-group", { timeout: 5000 });
  await page.screenshot({ path: path.join(outDir, "overview.png"), fullPage: true });

  await page.click('a[href="#/daily"]');
  await page.waitForSelector(".daily-masthead", { timeout: 5000 });
  await page.waitForSelector(".daily-history-item", { timeout: 5000 });
  await page.waitForSelector(".daily-section", { timeout: 5000 });
  await page.waitForSelector(".daily-story-card", { timeout: 5000 });
  const historicalDaily = page.locator("[data-daily-date]").nth(1);
  if (await historicalDaily.count()) {
    const historicalDate = await historicalDaily.getAttribute("data-daily-date");
    await historicalDaily.click();
    await page.waitForSelector(`[data-daily-date="${historicalDate}"].active`, { timeout: 5000 });

    const refreshResponse = page.waitForResponse((response) => response.url().includes("/dashboard-data/daily/latest.json"));
    await page.evaluate(() => refreshCurrentBrandData());
    await refreshResponse;
    await page.waitForFunction(() => !document.querySelector("#health-pill")?.textContent?.includes("加载中"));
    if (!(await page.locator(`[data-daily-date="${historicalDate}"].active`).count())) {
      throw new Error("Background refresh reset the selected historical daily report");
    }

    await page.route("**/dashboard-data/latest.json", async (route) => {
      await route.fulfill({ status: 503, contentType: "application/json", body: "{}" });
    });
    await page.evaluate(() => refreshCurrentBrandData());
    await page.waitForFunction(() => document.querySelector("#health-pill")?.textContent?.includes("刷新失败"), null, { timeout: 5000 });
    if (!(await page.locator(`[data-daily-date="${historicalDate}"].active`).count())) {
      throw new Error("Failed background refresh discarded the selected historical report");
    }
    await page.unroute("**/dashboard-data/latest.json");

    await page.evaluate(() => refreshCurrentBrandData());
    await page.waitForFunction(() => document.querySelector("#health-pill")?.textContent === "Data healthy", null, { timeout: 5000 });
  }
  await page.screenshot({ path: path.join(outDir, "daily.png"), fullPage: true });

  await page.click('a[href="#/all"]');
  await page.waitForSelector(".all-feed", { timeout: 5000 });
  await page.waitForSelector('[data-all-source-filter="joybuy"]', { timeout: 5000 });
  await page.click('[data-all-source-filter="joybuy"]');
  await page.waitForSelector(".all-date-group", { timeout: 5000 });
  await page.screenshot({ path: path.join(outDir, "all.png"), fullPage: true });

  await page.click('a[href="#/settings"]');
  await page.waitForSelector(".settings-layout", { timeout: 5000 });
  await page.waitForSelector(".settings-card", { timeout: 5000 });
  await page.screenshot({ path: path.join(outDir, "settings.png"), fullPage: true });

  await page.click('a[href="#/diting/ai-daily"]');
  await page.waitForSelector(".diting-digest-feed", { timeout: 5000 });
  await page.waitForSelector(".diting-card", { timeout: 5000 });
  await page.waitForSelector('[data-route="aiDaily"].active', { timeout: 5000 });
  await page.screenshot({ path: path.join(outDir, "ai-daily.png"), fullPage: true });

  await page.click('a[href="#/diting/tg-daily"]');
  await page.waitForSelector(".diting-digest-feed", { timeout: 5000 });
  await page.waitForSelector('[data-route="tgDaily"].active', { timeout: 5000 });
  await page.click('[data-dt-date="2026-10-20"]');
  await page.waitForSelector('[data-dt-date="2026-10-20"].active', { timeout: 5000 });
  await page.waitForSelector('.tg-digest-card .media-video-thumb[src*="/dt/assets/tg-media/"]', { timeout: 5000 });
  const dtVideoSources = page.locator('.tg-digest-card video source[src*="/dt/assets/tg-media/"]');
  if (await dtVideoSources.count()) throw new Error("TG digest still renders deleted dt MP4 files as playable video");
  const tgPosterLink = page.locator('.tg-digest-card .media-video-link[aria-label="打开原文查看视频"]').first();
  if (!(await tgPosterLink.count())) throw new Error("TG video poster does not link to the original Telegram post");
  const tgPosterHref = await tgPosterLink.getAttribute("href");
  if (!/^https:\/\/(?:www\.)?(?:t\.me|telegram\.me)\//i.test(tgPosterHref || "")) {
    throw new Error(`TG video poster links to an unexpected destination: ${tgPosterHref || "missing"}`);
  }
  const videoCommentCard = page.locator('.tg-digest-card').filter({
    has: page.locator('a[href="https://t.me/zaihuapd/44518"]'),
  });
  const commentButton = videoCommentCard.locator("[data-diting-comments]");
  if (!(await commentButton.count())) throw new Error("Historical TG video-comment fixture is unavailable");
  const beforeCommentRequests = requestedPaths.filter((value) => value.includes("/dashboard-data/lazy/tg-replies/")).length;
  await commentButton.click();
  await page.waitForSelector(".diting-comment-item", { timeout: 5000 });
  const dtCommentVideoSources = page.locator('.diting-comment-item video source[src*="/dt/assets/tg-media/"]');
  if (await dtCommentVideoSources.count()) throw new Error("TG comments still render deleted dt MP4 files as playable video");
  const dtCommentPosterLinks = page.locator('.diting-comment-item .media-video-link[aria-label="打开原文查看视频"]');
  if (!(await dtCommentPosterLinks.count())) throw new Error("Historical TG comment video poster is unavailable");
  const afterCommentRequests = requestedPaths.filter((value) => value.includes("/dashboard-data/lazy/tg-replies/")).length;
  if (afterCommentRequests <= beforeCommentRequests) throw new Error("TG comments were not loaded lazily from a separate payload");
  await page.click(".conversation-drawer-close");
  const tgHistoryQuery = historicalFixtureQuery("tg");
  await page.click('[data-dt-history-toggle="tg"]');
  await page.waitForSelector('[data-dt-history-panel="tg"]', { timeout: 5000 });
  const tgHistoryInput = page.locator('[data-dt-history-input="tg"]');
  await tgHistoryInput.fill(tgHistoryQuery);
  await tgHistoryInput.press("Enter");
  const tgHistoryResult = page.locator(`[data-dt-history-results="tg"] [data-dt-history-jump][data-dt-history-date="${HISTORICAL_FIXTURE_DATE}"]`);
  await tgHistoryResult.waitFor({ state: "visible", timeout: 15000 });
  const tgHistoryFacetCount = await page.locator('[data-dt-history-facet="tg"] option').count();
  if (tgHistoryFacetCount <= 1) throw new Error("TG history search did not expose channel facets");
  await tgHistoryResult.click();
  await page.waitForSelector(".tg-digest-card.search-target", { timeout: 5000 });
  await page.screenshot({ path: path.join(outDir, "tg-daily.png"), fullPage: true });

  await page.click('a[href="#/daily"]');
  await page.waitForSelector(".daily-story-card", { timeout: 5000 });
  const detailLink = await page.$('.daily-story-card a[href^="#/intel/"]');
  if (detailLink) {
    const detailHref = await detailLink.evaluate((node) => node.getAttribute("href"));
    await page.click(`.daily-story-card a[href="${detailHref}"]`);
    await page.waitForSelector(".read-detail", { timeout: 5000 });
    await page.waitForSelector(".related-source-chip", { timeout: 5000 });
    await page.click('[data-detail-lang="original"]');
    await page.waitForSelector(".score-contribution-list", { timeout: 5000 });
    await page.screenshot({ path: path.join(outDir, "detail.png"), fullPage: true });
  }

    if (errors.length) throw new Error(errors.join("\\n"));
    console.log("Dashboard browser verification passed.");
    console.log(`Screenshots: ${path.relative(root, outDir)}`);
  } finally {
    if (browser) await browser.close().catch(() => {});
    if (server) await new Promise((resolve) => server.close(resolve));
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
