/** 실제 격리 서버에서 스타일 구성의 모델별 LoRA 후보와 저장·선택 화면을 확인합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { expect } = require("playwright/test");

const verificationBaseUrl = process.env.STYLE_LORA_FILTER_TEST_URL || "http://127.0.0.1:18418";
const evidenceDirectory = path.resolve(__dirname, "../runtime/verification/lora-model-filter-20261201");

/** 글로벌·프로젝트·수동 조합에서 실제 Anima용 파일만 선택할 수 있는지 검사합니다. */
async function verifyStyleLoraFilter(browser, viewport) {
  const context = await browser.newContext({ viewport });
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  try {
    const login = await context.request.post(`${verificationBaseUrl}/api/login`, { data: { password: "test" } });
    assert.equal(login.status(), 200);
    const workspace = await (await context.request.get(`${verificationBaseUrl}/api/style-workspace`)).json();
    assert.equal(workspace.loraCatalog.length, 4);
    assert.deepEqual(workspace.components.map(component => component.identifier), ["lora:first.safetensors"]);
    await page.goto(`${verificationBaseUrl}/style#global-settings`);
    await expect(page.locator("#preview-application")).toBeVisible();
    await expect(page.locator('[data-settings-available^="lora:"]')).toHaveCount(1);
    const availableComponents = await page.locator('[data-settings-available^="lora:"]').evaluateAll(inputs =>
      inputs.map(input => input.dataset.settingsAvailable));
    assert.deepEqual(availableComponents, ["lora:first.safetensors"]);
    await page.goto(`${verificationBaseUrl}/style#create`);
    await page.locator("#settings-project-name").fill(`LoRA 필터 ${viewport.width} ${Date.now()}`);
    await page.locator("#settings-case-prompt-0").fill("still_life, red_cube");
    const projectLoras = page.locator('[data-settings-component^="lora:"][data-settings-policy="enabled"]');
    assert.deepEqual(await projectLoras.evaluateAll(inputs => inputs.map(input => input.dataset.settingsComponent)), ["lora:first.safetensors"]);
    await projectLoras.check();
    const savedResponse = page.waitForResponse(response => response.url().endsWith("/api/style-projects") && response.request().method() === "POST");
    await page.locator('form.settings-form button[type="submit"]').click();
    const savedProject = await savedResponse;
    assert.equal(savedProject.status(), 201, await savedProject.text());
    await expect(page.locator('form.settings-form button[type="submit"]')).toBeEnabled();
    await page.goto(`${verificationBaseUrl}/style#generation`);
    await page.locator('.page-heading [data-generation-action="open-generator"]').click();
    await page.getByText("직접 조합 지정", { exact: true }).click();
    await page.locator('[data-generation-action="prepare"]').click();
    await expect(page.locator(".generation-component")).toHaveCount(2);
    assert.deepEqual(await page.locator("[data-generation-component]").evaluateAll(inputs =>
      inputs.map(input => input.dataset.generationComponent)), ["lora:first.safetensors", "lora:first.safetensors"]);
    const comparisonButtonsDisabled = await page.evaluate(() => {
      const buttonStates = [];
      const container = document.createElement("div");
      for (const name of ["first", "second", "third", "fourth"]) {
        container.innerHTML = persistentComponentDifferenceRow({ identifier: `lora:${name}.safetensors`, name, kind: "LoRA", differenceKind: "A에만 있음", firstStrength: 0.5 });
        buttonStates.push(container.querySelector("button").disabled);
      }
      return buttonStates;
    });
    assert.deepEqual(comparisonButtonsDisabled, [false, true, true, true]);
    assert.deepEqual(pageErrors, []);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: path.join(evidenceDirectory, `style-lora-filter-${viewport.width}.png`), fullPage: true });
  } finally {
    await context.close();
  }
}

/** 운영 서버와 분리된 검증 서버에서 Desktop과 Mobile을 확인합니다. */
async function main() {
  if (!verificationBaseUrl.startsWith("http://127.0.0.1:18418")) throw new Error("격리된 LoRA 필터 검증 서버에서 실행해 주세요.");
  filesystem.mkdirSync(evidenceDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  try {
    await verifyStyleLoraFilter(browser, { width: 1440, height: 1000 });
    await verifyStyleLoraFilter(browser, { width: 390, height: 844 });
    console.log("Passed: Style global/project/manual generation selectors show only matching LoRAs on desktop/mobile.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
