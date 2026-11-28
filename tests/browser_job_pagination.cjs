/** Mock API와 실제 화면에서 큰 작업 목록의 페이지 이동과 Polling 중 입력 보존을 검증합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { createPromptFixtures, createPromptHandler } = require("./browser_prompt_manager.cjs");

const screenshotDirectory = path.resolve(__dirname, "..", "runtime", "verification", "job-pagination");

/** 작업을 실제로 생성하지 않고 전체 건수와 현재 페이지에 맞는 조회 응답만 제공합니다. */
function createPaginationRequestHandler(fixtures) {
  const baseHandler = createPromptHandler(fixtures);
  return async function handlePaginationRequest(route) {
    const requestUrl = new URL(route.request().url());
    const requestPath = requestUrl.pathname;
    let response;
    if (requestPath === "/api/job-folders") {
      response = { total_count: fixtures.totalJobs, unassigned_count: fixtures.totalJobs, items: [{
        folder_id: "lighting-folder", name: "조명 비교", path: "조명 비교", path_ids: ["lighting-folder"],
        parent_id: null, depth: 1, descendant_folder_count: 0, job_count: fixtures.totalJobs,
      }] };
    } else if (requestPath === "/api/jobs") {
      const pageNumber = Number(requestUrl.searchParams.get("page"));
      const hasSearch = Boolean(requestUrl.searchParams.get("search"));
      const totalJobs = hasSearch ? 95 : fixtures.totalJobs;
      fixtures.queries.push({ pageNumber, search: requestUrl.searchParams.get("search"), folder: requestUrl.searchParams.get("folder_id") });
      const jobs = [];
      const firstJobNumber = (pageNumber - 1) * 10 + 1;
      for (let jobNumber = firstJobNumber; jobNumber <= Math.min(firstJobNumber + 9, totalJobs); jobNumber += 1) {
        jobs.push({ job_id: `pagination-job-${jobNumber}`, workflow: "anima", description: `작업 ${jobNumber} · 갱신 ${fixtures.revision}`,
          created_at: "2026-11-28T01:00:00Z", request_count: 1, status: "completed", status_counts: { completed: 1 },
          summary: { body: { prompt: `장면 ${jobNumber}` }, settings: { width: 1024, height: 1536, cfg: 1, steps: 12 }, loras: [] } });
      }
      response = { items: jobs, page: pageNumber, page_size: 10, total: totalJobs,
        total_pages: Math.max(1, Math.ceil(totalJobs / 10)), active_count: 0 };
    } else {
      await baseHandler(route);
      return;
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(response) });
  };
}

/** 지정한 작업 페이지의 조회와 표시가 모두 끝날 때까지 기다립니다. */
async function waitForPaginationPage(browserPage, pageNumber) {
  await browserPage.waitForFunction(expectedPage => applicationState.currentView === "jobs" &&
    applicationState.jobsPage === expectedPage && !applicationState.jobsLoading &&
    document.getElementById("jobs-page-jump-form").dataset.currentPage === String(expectedPage), pageNumber);
}

/** 총 페이지·처음/끝 링크·직접 입력·History·필터·입력 보존을 화면 크기별로 확인합니다. */
async function verifyJobPagination(browser, viewport, screenshotName) {
  const fixtures = Object.assign(createPromptFixtures(), { totalJobs: 1237, revision: 0, queries: [] });
  const browserPage = await browser.newPage({ viewport });
  const pageErrors = [];
  browserPage.on("pageerror", error => pageErrors.push(error.message));
  try {
    await browserPage.route("**/*", createPaginationRequestHandler(fixtures));
    await browserPage.goto("http://home-server.test/?view=jobs&page=1");
    await waitForPaginationPage(browserPage, 1);
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 1,237개 · 1 / 124 페이지");
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="124"]').count(), 1);
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="7"]').count(), 1);
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="0"]').isDisabled(), true);
    await browserPage.locator("#jobs-page-number").fill("40");
    await browserPage.locator("#jobs-page-number").press("Enter");
    await waitForPaginationPage(browserPage, 40);
    assert.match(browserPage.url(), /page=40/);
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 1,237개 · 40 / 124 페이지");
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="1"]').count(), 1);
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="124"]').count(), 1);
    assert.equal(await browserPage.locator(".jobs-page-gap").count(), 2);
    assert.deepEqual(await browserPage.locator('#jobs-pagination a[aria-current="page"]').allTextContents(), ["40"]);
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="37"]').count(), 1);
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="43"]').count(), 1);
    await browserPage.locator("#jobs-page-number").fill("17");
    fixtures.revision += 1;
    await browserPage.evaluate(() => loadJobs());
    assert.equal(await browserPage.locator("#jobs-page-number").inputValue(), "17");
    assert.equal(await browserPage.locator("#jobs-page-number").evaluate(input => document.activeElement === input), true);
    fixtures.totalJobs = 1247;
    await browserPage.evaluate(() => loadJobs());
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 1,247개 · 40 / 125 페이지");
    assert.equal(await browserPage.locator("#jobs-page-number").inputValue(), "17");
    assert.equal(await browserPage.locator("#jobs-page-number").getAttribute("max"), "125");
    for (const invalidPage of ["0", "126", "1.5", ""]) {
      await browserPage.locator("#jobs-page-number").fill(invalidPage);
      await browserPage.locator('#jobs-page-jump-form button[type="submit"]').click();
      assert.equal(await browserPage.locator("#jobs-page-number").evaluate(input => input.validity.valid), false);
      assert.match(browserPage.url(), /page=40/);
    }
    await browserPage.locator('#jobs-pagination [data-jobs-page="125"]').click();
    await waitForPaginationPage(browserPage, 125);
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 1,247개 · 125 / 125 페이지");
    assert.equal(await browserPage.locator('#jobs-pagination [data-jobs-page="126"]').isDisabled(), true);
    await browserPage.goBack();
    await waitForPaginationPage(browserPage, 40);
    await browserPage.goForward();
    await waitForPaginationPage(browserPage, 125);
    await browserPage.locator('#jobs-pagination [data-jobs-page="1"]').click();
    await waitForPaginationPage(browserPage, 1);
    await browserPage.locator("#jobs-page-number").fill("40");
    await browserPage.locator('#jobs-page-jump-form button[type="submit"]').click();
    await waitForPaginationPage(browserPage, 40);
    assert.equal(await browserPage.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    await browserPage.locator("#jobs-pagination").screenshot({ path: path.join(screenshotDirectory, screenshotName) });
    await browserPage.locator("#jobs-page-overview").screenshot({ path: path.join(screenshotDirectory, `overview-${screenshotName}`) });
    await browserPage.locator('#jobs-pagination [data-jobs-page="1"]').click();
    await waitForPaginationPage(browserPage, 1);
    await browserPage.locator("#jobs-page-number").fill("17");
    await browserPage.locator("#jobs-search").fill("조명");
    await browserPage.locator("#jobs-search").press("Enter");
    await waitForPaginationPage(browserPage, 1);
    assert.equal(await browserPage.locator("#jobs-page-number").inputValue(), "1");
    await browserPage.locator("#jobs-page-number").fill("7");
    await browserPage.locator("#jobs-page-number").press("Enter");
    await waitForPaginationPage(browserPage, 7);
    assert.equal(new URL(browserPage.url()).searchParams.get("search"), "조명");
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 95개 · 7 / 10 페이지");
    await browserPage.goto("http://home-server.test/?view=jobs&page=1&folder_id=lighting-folder&search=조명");
    await waitForPaginationPage(browserPage, 1);
    await browserPage.locator("#jobs-page-number").fill("7");
    await browserPage.locator('#jobs-page-jump-form button[type="submit"]').click();
    await waitForPaginationPage(browserPage, 7);
    const destination = new URL(browserPage.url());
    assert.equal(destination.searchParams.get("folder_id"), "lighting-folder");
    assert.equal(destination.searchParams.get("search"), "조명");
    const lastPageLink = new URL(await browserPage.locator('#jobs-pagination [data-jobs-page="10"]').getAttribute("href"), browserPage.url());
    assert.equal(lastPageLink.searchParams.get("folder_id"), "lighting-folder");
    assert.equal(lastPageLink.searchParams.get("search"), "조명");
    await browserPage.locator("#clear-jobs-search").click();
    await waitForPaginationPage(browserPage, 1);
    fixtures.totalJobs = 7;
    await browserPage.evaluate(() => loadJobs());
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 7개 · 1 / 1 페이지");
    assert.equal(await browserPage.locator("#jobs-pagination").isVisible(), false);
    assert.equal(await browserPage.locator("#jobs-page-jump-form").isVisible(), false);
    fixtures.totalJobs = 0;
    await browserPage.evaluate(() => loadJobs());
    assert.equal(await browserPage.locator("#jobs-page-summary").textContent(), "총 0개 · 0 / 0 페이지");
    assert.equal(await browserPage.locator("#jobs-pagination").isVisible(), false);
    assert.equal(await browserPage.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    assert.deepEqual(pageErrors, []);
  } finally {
    await browserPage.close();
  }
}

/** 운영 API를 호출하지 않고 Desktop과 좁은 Mobile에서 작업 목록 이동을 검증합니다. */
async function main() {
  filesystem.mkdirSync(screenshotDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  try {
    await verifyJobPagination(browser, { width: 1440, height: 1000 }, "desktop.png");
    await verifyJobPagination(browser, { width: 320, height: 844 }, "mobile.png");
    console.log("Passed: page totals, first/last links, direct jumps, validation, input preservation, history, filters, empty/single-page results, desktop/mobile layout.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
