/** 실제 DB·API와 Edge에서 3단계 폴더 분류·조회·삭제 및 Mobile UI를 검증합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const network = require("node:net");
const { spawn } = require("node:child_process");
const { chromium } = require("playwright");

const projectDirectory = path.resolve(__dirname, "..");
const artifactDirectory = path.join(projectDirectory, "runtime", "browser-check");

/** 충돌 없는 임시 포트를 운영체제에서 얻습니다. */
async function availableJobFolderPort() {
  const server = network.createServer();
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  await new Promise(resolve => server.close(resolve));
  return port;
}

/** 테스트 서버가 응답하거나 기동 오류가 확인될 때까지 제한 시간만 기다립니다. */
async function waitForJobFolderServer(baseUrl, process, readLogs) {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    if (process.exitCode !== null) throw new Error(readLogs());
    try { if ((await fetch(`${baseUrl}/api/session`)).ok) return; } catch {}
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(`Server startup timeout: ${readLogs()}`);
}

/** Mobile 패널을 필요할 때만 펼치고 안정적인 폴더 ID로 탐색합니다. */
async function navigateHistoryFolder(page, identifier) {
  if (!await page.locator("#jobs-folder-panel").evaluate(panel => panel.open)) {
    await page.locator("#jobs-folder-panel-title").click();
  }
  await page.locator(`[data-history-folder="${identifier}"]`).click();
  await page.waitForFunction(folderIdentifier => applicationState.jobFolderId === folderIdentifier && !applicationState.jobsLoading, identifier);
}

/** 선택한 12개 작업의 파일 이동 취소·부분 실패·보호·잠금·재시도를 실제 API로 검증합니다. */
async function verifySelectedJobOutputMovement(page, baseUrl, runtimeDirectory, width) {
  const destinationDirectory = path.join(runtimeDirectory, "outputs", "archive");
  filesystem.mkdirSync(destinationDirectory);
  const collisionPath = path.join(destinationDirectory, "folder-job-11-0.png");
  filesystem.writeFileSync(collisionPath, "keep destination");
  await page.request.patch(`${baseUrl}/api/jobs/folder-job-11/protection`, { data: { deletion_protected: true } });
  await page.evaluate(() => loadJobs());
  assert.equal(await page.locator("#move-selected-job-outputs").textContent(), "선택 작업 파일 이동 (12)");
  const movementRequests = [];
  let releaseMovementRequest;
  let rejectNextMovement = false;
  const movementRequestGate = new Promise(resolve => { releaseMovementRequest = resolve; });

  /** 첫 이동은 응답을 지연하고 이후 요청은 실패 응답 또는 실제 서버로 전달합니다. */
  async function handleMovementRequest(route) {
    movementRequests.push(route.request().postDataJSON());
    await movementRequestGate;
    if (rejectNextMovement) {
      rejectNextMovement = false;
      await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "이동 요청 실패 검증" }) });
    } else await route.continue();
  }

  await page.route("**/api/jobs/outputs/move-batch", handleMovementRequest);
  try {
    await page.locator("#move-selected-job-outputs").click();
    await page.locator('[data-folder-path="archive"]').click();
    await page.locator("#folder-picker-confirm").waitFor({ state: "visible" });
    await page.locator("#folder-picker-cancel").click();
    assert.equal(movementRequests.length, 0);
    assert.equal(await page.evaluate(() => applicationState.selectedJobIds.size), 12);
    assert.equal(await page.evaluate(() => document.activeElement.id), "move-selected-job-outputs");
    await page.locator("#move-selected-job-outputs").click();
    await page.locator('[data-folder-path="archive"]').click();
    const firstMovementRequest = page.waitForRequest(request => request.url().endsWith("/api/jobs/outputs/move-batch"));
    await page.locator("#folder-picker-confirm").click();
    await firstMovementRequest;
    await page.waitForFunction(() => applicationState.movingSelectedJobOutputs);
    assert.equal(await page.locator("#toggle-job-selection").isDisabled(), true);
    assert.equal(await page.locator("#delete-selected-job-history").isDisabled(), true);
    assert.equal(await page.locator("#move-selected-job-folder").isDisabled(), true);
    assert.equal(await page.locator("#jobs-pagination").getAttribute("inert"), "");
    await page.evaluate(() => moveSelectedJobOutputs());
    assert.equal(movementRequests.length, 1);
    assert.equal(movementRequests[0].job_ids.length, 12);
    assert.equal(movementRequests[0].job_ids.includes("folder-job-11"), true);
    releaseMovementRequest();
    await page.waitForFunction(() => !applicationState.movingSelectedJobOutputs && !applicationState.jobsLoading && applicationState.selectedJobIds.size === 1);
    assert.deepEqual(await page.evaluate(() => [...applicationState.selectedJobIds]), ["folder-job-11"]);
    assert.equal(filesystem.readFileSync(collisionPath, "utf8"), "keep destination");
    assert.match(await page.locator("#notice").textContent(), /작업 1개 실패/);
    assert.equal((await (await page.request.get(`${baseUrl}/api/jobs/folder-job-11`)).json()).deletion_protected, true);
    await page.screenshot({ path: path.join(artifactDirectory, `job-files-partial-${width}.png`) });
    rejectNextMovement = true;
    await page.locator("#move-selected-job-outputs").click();
    await page.locator("#folder-picker-confirm").click();
    await page.waitForFunction(() => !applicationState.movingSelectedJobOutputs && document.getElementById("notice").textContent.includes("이동 요청 실패 검증"));
    assert.equal(await page.evaluate(() => applicationState.selectedJobIds.size), 1);
    assert.equal(await page.locator("#move-selected-job-outputs").isEnabled(), true);
    await page.locator("#move-selected-job-outputs").click();
    await page.locator("#folder-picker-name").fill("일괄 이동 재시도");
    await page.locator("#folder-picker-create").click();
    await page.waitForFunction(() => outputFolderPickerState.path === "일괄 이동 재시도" && outputFolderPickerState.loaded && !outputFolderPickerState.loading);
    await page.locator("#folder-picker-confirm").click();
    await page.waitForFunction(() => !applicationState.movingSelectedJobOutputs && !applicationState.jobsLoading && applicationState.selectedJobIds.size === 0);
    assert.deepEqual(movementRequests.at(-1), { job_ids: ["folder-job-11"], destination_folder: "일괄 이동 재시도" });
    const retriedOutputs = await (await page.request.get(`${baseUrl}/api/outputs?job_id=folder-job-11`)).json();
    assert.equal(retriedOutputs.total, 4);
    assert.equal(retriedOutputs.files.every(output => output.path.startsWith("일괄 이동 재시도/")), true);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await page.locator("#select-every-job").click();
    await page.waitForFunction(() => applicationState.selectedJobIds.size === 12);
  } finally {
    releaseMovementRequest();
    await page.unroute("**/api/jobs/outputs/move-batch", handleMovementRequest);
  }
}

/** 매 요청마다 추첨하는 Seed를 제외하고 사용자가 입력한 생성 초안을 읽습니다. */
async function readSubmissionDraft(page) {
  return page.evaluate(() => ({
    body: generateBody(),
    settings: {
      width: Number(element("anima-width").value), height: Number(element("anima-height").value),
      steps: Number(element("anima-steps").value), cfg: Number(element("anima-cfg").value),
    },
    description: element("job-description").value, count: element("generate-count").value,
  }));
}

/** 생성 화면의 분류 생성·자동 선택·입력 유지·오류 복구와 제출 Payload를 검증합니다. */
async function verifySubmissionJobFolderCreation(page, baseUrl, parentFolder, childFolder, leafFolder, width) {
  await page.locator('[data-view="generate"]:visible').first().click();
  await page.locator("#generate-anima-prompt").fill("분류 생성 전 작성한 Prompt\nkeep this draft");
  await page.locator("#generate-count").fill("3");
  await page.locator("#job-description").fill("분류 생성 중 보존할 설명");
  await page.locator("#job-history-folder").selectOption(leafFolder.folder_id);
  const originalInputs = await readSubmissionDraft(page);
  const originalHistoryScope = await page.evaluate(() => [applicationState.jobFolderId, applicationState.jobSearch, applicationState.jobsPage]);
  await page.locator("#create-submission-job-folder").click();
  assert.equal(await page.locator("#job-folder-parent").inputValue(), childFolder.folder_id);
  assert.equal(await page.locator(`#job-folder-parent option[value="${leafFolder.folder_id}"]`).count(), 0);
  await page.locator("#job-folder-name").fill("취소할 분류");
  await page.evaluate(() => loadJobs());
  assert.equal(await page.locator("#job-folder-name").inputValue(), "취소할 분류");
  await page.locator("#job-folder-editor-cancel").click();
  assert.equal(await page.locator("#job-history-folder").inputValue(), leafFolder.folder_id);
  await page.waitForFunction(() => document.activeElement.id === "create-submission-job-folder");
  await page.locator("#job-history-folder").selectOption(parentFolder.folder_id);
  await page.locator("#create-submission-job-folder").click();
  assert.equal(await page.locator("#job-folder-parent").inputValue(), parentFolder.folder_id);
  await page.locator("#job-folder-name").fill("생성 화면 새 분류");
  let releaseFolderCreation;
  const folderCreationGate = new Promise(resolve => { releaseFolderCreation = resolve; });
  const folderCreationRequests = [];

  /** 분류 생성 응답을 지연하여 중복 저장과 저장 중 Dialog 닫기를 검증합니다. */
  async function handleFolderCreationRequest(route) {
    if (route.request().method() === "POST") {
      folderCreationRequests.push(route.request().postDataJSON());
      await folderCreationGate;
    }
    await route.continue();
  }

  await page.route("**/api/job-folders", handleFolderCreationRequest);
  try {
    const creationRequest = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith("/api/job-folders"));
    await page.locator("#job-folder-editor-save").click();
    await creationRequest;
    assert.equal(await page.locator("#job-folder-name").isDisabled(), true);
    assert.equal(await page.locator("#job-folder-editor-cancel").isDisabled(), true);
    assert.equal(await page.locator("#create-submission-job-folder").isDisabled(), true);
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#job-folder-editor").evaluate(dialog => dialog.open), true);
    releaseFolderCreation();
    await page.waitForFunction(() => !document.getElementById("job-folder-editor").open && !jobHistoryFolderState.busy && !applicationState.jobsLoading);
    const folders = await (await page.request.get(`${baseUrl}/api/job-folders`)).json();
    const createdFolder = folders.items.find(folder => folder.name === "생성 화면 새 분류");
    assert.equal(createdFolder.parent_id, parentFolder.folder_id);
    assert.equal(await page.locator("#job-history-folder").inputValue(), createdFolder.folder_id);
    await page.waitForFunction(() => document.activeElement.id === "create-submission-job-folder");
    assert.deepEqual(await readSubmissionDraft(page), originalInputs);
    assert.deepEqual(await page.evaluate(() => [applicationState.jobFolderId, applicationState.jobSearch, applicationState.jobsPage]), originalHistoryScope);
    assert.deepEqual(folderCreationRequests, [{ name: "생성 화면 새 분류", parent_id: parentFolder.folder_id }]);
    await page.locator("#create-submission-job-folder").click();
    await page.locator("#job-folder-parent").selectOption(parentFolder.folder_id);
    await page.locator("#job-folder-name").fill("생성 화면 새 분류");
    await page.locator("#job-folder-editor-save").click();
    await page.waitForFunction(() => !jobHistoryFolderState.busy && document.getElementById("job-folder-editor-status").textContent.includes("같은 이름"));
    assert.equal(await page.locator("#job-folder-name").inputValue(), "생성 화면 새 분류");
    assert.equal(await page.locator("#job-history-folder").inputValue(), createdFolder.folder_id);
    await page.keyboard.press("Escape");
    await page.locator("#job-history-folder").selectOption("");
    await page.locator("#create-submission-job-folder").click();
    assert.equal(await page.locator("#job-folder-parent").inputValue(), "");
    await page.locator("#job-folder-name").fill("생성 화면 최상위");
    await page.locator("#job-folder-editor-save").click();
    await page.waitForFunction(() => !document.getElementById("job-folder-editor").open && !jobHistoryFolderState.busy && !applicationState.jobsLoading);
    const selectedFolderIdentifier = await page.locator("#job-history-folder").inputValue();
    assert.ok(selectedFolderIdentifier);
    assert.notEqual(selectedFolderIdentifier, createdFolder.folder_id);
    const submissionRequests = [];
    await page.route("**/api/batches", async route => {
      submissionRequests.push(route.request().postDataJSON());
      await route.fulfill({ contentType: "application/json", body: JSON.stringify({ job_count: 1, request_ids: ["submission-check"] }) });
    });
    const submissionResponse = page.waitForResponse(response => response.url().endsWith("/api/batches"));
    await page.locator("#submit-button").click();
    await submissionResponse;
    await page.waitForFunction(() => !document.getElementById("submit-button").disabled && !applicationState.jobsLoading);
    assert.equal(submissionRequests[0].folder_id, selectedFolderIdentifier);
    assert.deepEqual(submissionRequests[0].body, originalInputs.body);
    for (const [settingName, settingValue] of Object.entries(originalInputs.settings)) {
      assert.equal(submissionRequests[0].settings[settingName], settingValue);
    }
    await page.unroute("**/api/batches");
    await page.locator("#generate-workflow").selectOption("minimax_h3");
    await page.locator("#create-submission-job-folder").click();
    assert.equal(await page.locator("#job-folder-parent").inputValue(), selectedFolderIdentifier);
    await page.locator("#job-folder-editor-cancel").click();
    await page.locator("#generate-workflow").selectOption("anima");
    await page.locator("#job-history-folder").selectOption(leafFolder.folder_id);
    await page.locator(".submit-panel").screenshot({ path: path.join(artifactDirectory, `job-folder-generation-${width}.png`) });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await page.locator('[data-view="jobs"]:visible').first().click();
    await page.waitForFunction(() => !applicationState.jobsLoading);
  } finally {
    releaseFolderCreation();
    await page.unroute("**/api/job-folders", handleFolderCreationRequest);
    await page.unroute("**/api/batches");
  }
}

/** 같은 실제 시나리오를 Desktop·Mobile에서 반복하고 결과 화면을 남깁니다. */
async function verifyJobHistoryFolders(browser, width) {
  const runtimeDirectory = filesystem.mkdtempSync(path.join(artifactDirectory, `job-folders-${width}-`));
  const baseUrl = `http://127.0.0.1:${await availableJobFolderPort()}`;
  const serverProcess = spawn("python", [path.join(__dirname, "job_folder_browser_server.py"), runtimeDirectory, new URL(baseUrl).port], {
    cwd: projectDirectory, env: { ...process.env, PYTHONPATH: `${projectDirectory}${path.delimiter}${__dirname}`, PYTHONUTF8: "1" },
    windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
  });
  let logs = "";
  serverProcess.stdout.on("data", data => { logs = (logs + data.toString()).slice(-20000); });
  serverProcess.stderr.on("data", data => { logs = (logs + data.toString()).slice(-20000); });
  const context = await browser.newContext({ viewport: { width, height: 900 }, isMobile: width < 600, hasTouch: width < 600 });
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  try {
    await waitForJobFolderServer(baseUrl, serverProcess, () => logs);
    await page.goto(`${baseUrl}/?view=jobs`);
    await page.locator("#login-password").fill("test");
    await page.locator('#login-form button[type="submit"]').click();
    await page.locator('[data-job-prompt-card="running-job"]').waitFor();
    const initialFolders = await (await page.request.get(`${baseUrl}/api/job-folders`)).json();
    const root = initialFolders.items.find(folder => folder.name === "인물 A");
    const child = initialFolders.items.find(folder => folder.name === "표정 비교");
    const leaf = initialFolders.items.find(folder => folder.name === "최종 후보");
    const background = initialFolders.items.find(folder => folder.name === "배경 실험");
    assert.equal(initialFolders.total_count, 25);
    assert.equal(await page.locator("#jobs-folder-panel").evaluate(panel => panel.open), width >= 800);
    await verifySubmissionJobFolderCreation(page, baseUrl, root, child, leaf, width);
    await navigateHistoryFolder(page, root.folder_id);
    assert.match(await page.locator("#jobs-folder-count").textContent(), /23개/);
    await page.screenshot({ path: path.join(artifactDirectory, `job-folders-overview-${width}.png`) });
    await page.locator("#jobs-search").fill("조명 비교");
    await page.locator("#jobs-search").press("Enter");
    await page.waitForFunction(() => applicationState.jobSearch === "조명 비교" && !applicationState.jobsLoading);
    await page.locator('#jobs-pagination [data-jobs-page="2"]').first().click();
    await page.waitForFunction(() => applicationState.jobsPage === 2 && !applicationState.jobsLoading);
    assert.match(page.url(), /folder_id=/);
    assert.match(page.url(), /search=/);
    await page.locator('[data-view="generate"]:visible').first().click();
    await page.locator("#job-description").fill("편집 중 생성 입력");
    await page.locator("#job-history-folder").selectOption(leaf.folder_id);
    await page.locator('[data-view="jobs"]:visible').first().click();
    await page.waitForFunction(() => applicationState.jobsPage === 2 && !applicationState.jobsLoading);
    assert.equal(await page.locator("#jobs-search").inputValue(), "조명 비교");
    await page.goBack();
    await page.waitForFunction(() => applicationState.currentView === "generate");
    assert.equal(await page.locator("#job-description").inputValue(), "편집 중 생성 입력");
    await page.goForward();
    await page.waitForFunction(() => applicationState.currentView === "jobs" && !applicationState.jobsLoading);
    const thumbnail = page.locator("[data-job-result-preview]").first();
    await thumbnail.waitFor();
    assert.equal(await thumbnail.locator("img").evaluate(image => image.complete && image.naturalWidth > 0), true);
    await thumbnail.click();
    await page.waitForFunction(() => document.getElementById("image-preview-dialog").open && !outputPreviewNavigationState.loading);
    assert.equal(await page.evaluate(() => outputPreviewNavigationState.filter.type), "job");
    const previewJob = await page.evaluate(() => outputPreviewNavigationState.filter.id);
    await page.locator("#image-preview-next").click();
    await page.waitForFunction(() => !outputPreviewNavigationState.loading);
    assert.equal(await page.evaluate(() => outputPreviewNavigationState.filter.id), previewJob);
    page.once("dialog", dialog => dialog.accept());
    await page.locator("#image-preview-delete").click();
    await page.waitForFunction(jobIdentifier =>
      applicationState.visibleJobs.find(job => job.job_id === jobIdentifier)?.preview_files.length === 3 &&
      !outputPreviewNavigationState.loading, previewJob);
    assert.equal(await page.evaluate(() => outputPreviewNavigationState.filter.id), previewJob);
    await page.locator("#image-preview-close").click();
    await page.locator("#toggle-job-selection").click();
    await page.locator("#select-every-job").click();
    await page.waitForFunction(() => applicationState.selectedJobIds.size === 12);
    await verifySelectedJobOutputMovement(page, baseUrl, runtimeDirectory, width);
    await page.locator("#move-selected-job-folder").click();
    await page.locator("#job-folder-move-dialog").waitFor({ state: "visible" });
    await page.locator(`#job-folder-move-tree input[value="${background.folder_id}"]`).check();
    await page.locator("#job-folder-move-save").click();
    await page.waitForFunction(() => !document.getElementById("job-folder-move-dialog").open && !applicationState.jobsLoading);
    assert.equal(await page.locator("[data-job-prompt-card]").count(), 0);
    assert.equal(await page.evaluate(() => applicationState.selectedJobIds.size), 0);
    await navigateHistoryFolder(page, root.folder_id);
    await page.locator('[data-select-job="running-job"]').check();
    assert.equal(await page.locator("#delete-selected-job-history").isDisabled(), true);
    assert.equal(await page.locator("#move-selected-job-outputs").isDisabled(), true);
    await page.locator('[data-select-job="folder-job-21"]').check();
    await page.locator("#move-selected-job-outputs").click();
    assert.match(await page.locator("#folder-picker-description").textContent(), /작업 1개.*진행 중·스타일 작업 1개는 제외/);
    await page.locator("#folder-picker-cancel").click();
    await page.locator('[data-select-job="folder-job-21"]').uncheck();
    assert.equal(await page.locator("#move-selected-job-folder").isEnabled(), true);
    await page.locator("#move-selected-job-folder").click();
    await page.locator("#job-folder-move-dialog").waitFor({ state: "visible" });
    await page.locator(`#job-folder-move-tree input[value="${background.folder_id}"]`).check();
    await page.locator("#job-folder-move-save").click();
    await page.waitForFunction(() => !document.getElementById("job-folder-move-dialog").open && !applicationState.jobsLoading);
    const runningJob = await (await page.request.get(`${baseUrl}/api/jobs/running-job`)).json();
    assert.equal(runningJob.folder_id, background.folder_id);
    assert.equal(runningJob.deletion_protected, true);
    assert.equal(runningJob.status, "running");
    await page.locator("#toggle-job-selection").click();
    await navigateHistoryFolder(page, leaf.folder_id);
    if (width < 800) await page.locator("#jobs-folder-panel-title").click();
    assert.equal(await page.locator("#create-job-folder").isDisabled(), true);
    await navigateHistoryFolder(page, child.folder_id);
    if (width < 800) await page.locator("#jobs-folder-panel-title").click();
    await page.locator("#create-job-folder").click();
    await page.locator("#job-folder-name").fill("새 후보");
    await page.evaluate(() => loadJobs());
    assert.equal(await page.locator("#job-folder-name").inputValue(), "새 후보");
    await page.locator("#job-folder-editor-save").click();
    await page.waitForFunction(() => !document.getElementById("job-folder-editor").open && !applicationState.jobsLoading);
    let folders = await (await page.request.get(`${baseUrl}/api/job-folders`)).json();
    const created = folders.items.find(folder => folder.name === "새 후보");
    assert.equal(created.depth, 3);
    await navigateHistoryFolder(page, created.folder_id);
    assert.equal(await page.locator("#jobs-folder-menu").evaluate(menu => menu.open), false);
    assert.equal(await page.locator("#edit-job-folder").isVisible(), true);
    await page.locator("#edit-job-folder").click();
    await page.locator("#job-folder-name").fill("이름 변경");
    await page.locator("#job-folder-parent").selectOption(background.folder_id);
    await page.locator("#job-folder-editor-save").click();
    await page.waitForFunction(() => !document.getElementById("job-folder-editor").open && !applicationState.jobsLoading);
    assert.equal(await page.locator("#jobs-folder-location").textContent(), "배경 실험 / 이름 변경");
    await navigateHistoryFolder(page, background.folder_id);
    await page.screenshot({ path: path.join(artifactDirectory, `job-folders-${width}.png`), fullPage: true });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await navigateHistoryFolder(page, root.folder_id);
    const beforeOutputs = await (await page.request.get(`${baseUrl}/api/outputs`)).json();
    await page.locator("#jobs-folder-menu summary").click();
    page.once("dialog", dialog => {
      assert.match(dialog.message(), /작업 이력과 결과물 파일은 유지/);
      dialog.accept();
    });
    await page.locator("#delete-job-folder").click();
    await page.waitForFunction(() => applicationState.jobFolderId === "unassigned" && !applicationState.jobsLoading);
    const afterOutputs = await (await page.request.get(`${baseUrl}/api/outputs`)).json();
    assert.equal(afterOutputs.total, beforeOutputs.total);
    folders = await (await page.request.get(`${baseUrl}/api/job-folders`)).json();
    assert.equal(folders.items.some(folder => folder.folder_id === leaf.folder_id), false);
    assert.equal(folders.total_count, 25);
    assert.equal(await page.locator("#job-history-folder").inputValue(), "");
    assert.equal(await page.locator("#job-description").inputValue(), "편집 중 생성 입력");
    await navigateHistoryFolder(page, created.folder_id);
    await page.request.delete(`${baseUrl}/api/job-folders/${created.folder_id}`);
    await page.evaluate(() => loadJobs());
    await page.waitForFunction(() => applicationState.jobFolderId === "unassigned" && !applicationState.jobsLoading);
    assert.deepEqual(pageErrors, []);
  } catch (error) {
    await page.screenshot({ path: path.join(artifactDirectory, `job-folders-error-${width}.png`), fullPage: true });
    error.message += `\n${logs.slice(-4000)}`;
    throw error;
  } finally {
    await context.close();
    serverProcess.kill();
    if (serverProcess.exitCode === null) await new Promise(resolve => serverProcess.once("exit", resolve));
  }
}

/** 운영과 무관한 두 격리 서버에서 실제 DB와 UI를 검증합니다. */
async function main() {
  filesystem.mkdirSync(artifactDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  try {
    for (const width of [1280, 390]) await verifyJobHistoryFolders(browser, width);
    process.stdout.write("Passed: generation folder creation, automatic selection, preserved drafts, submission payloads, job folders, bulk file movement and desktop/mobile layouts.\n");
  } finally { await browser.close(); }
}

main().catch(error => { process.stderr.write(`${error.stack}\n`); process.exitCode = 1; });
