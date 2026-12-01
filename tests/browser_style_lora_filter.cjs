/** 실제 격리 서버에서 스타일 구성의 모델별 LoRA 후보와 저장·선택 화면을 확인합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { expect } = require("playwright/test");

const verificationBaseUrl = process.env.STYLE_LORA_FILTER_TEST_URL || "http://127.0.0.1:18418";
const evidenceDirectory = path.resolve(__dirname, "../runtime/verification/style-moss-20261201");

/** 세 모델의 글로벌·프로젝트·수동 조합에서 맞는 LoRA와 기본값을 제공하는지 검사합니다. */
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
    assert.deepEqual(workspace.components.map(component => component.identifier), ["lora:first.safetensors", "lora:second.safetensors"]);
    assert.deepEqual(workspace.workflows.map(workflow => workflow.identifier), ["anima", "moss_base", "moss_sft"]);
    await page.goto(`${verificationBaseUrl}/style#global-settings`);
    await expect(page.locator("#preview-application")).toBeVisible();
    for (const workflow of ["anima", "moss_base", "moss_sft"]) {
      await page.locator("#settings-pipeline").selectOption(workflow);
      const availableComponents = await page.locator('[data-settings-available^="lora:"]').evaluateAll(inputs =>
        inputs.map(input => input.dataset.settingsAvailable));
      assert.deepEqual(availableComponents, [workflow === "anima" ? "lora:first.safetensors" : "lora:second.safetensors"]);
    }
    const savedGlobal = page.waitForResponse(response => response.url().endsWith("/api/style-settings") && response.request().method() === "PUT");
    await page.locator('#global-settings-form button[type="submit"]').click();
    assert.equal((await savedGlobal).status(), 200);
    await expect(page.locator('#global-settings-form button[type="submit"]')).toBeEnabled();

    for (const workflow of ["moss_sft", "moss_base", "anima"]) {
      const expectedComponent = workflow === "anima" ? "lora:first.safetensors" : "lora:second.safetensors";
      await page.goto(`${verificationBaseUrl}/style#create`);
      assert.equal(await page.locator("#settings-project-pipeline").inputValue(), "moss_sft");
      assert.equal(await page.locator("#settings-project-steps").inputValue(), "50");
      assert.equal(await page.locator("#settings-project-cfg").inputValue(), "3");
      await page.locator("#settings-project-pipeline").selectOption(workflow);
      assert.equal(await page.locator("#settings-project-steps").inputValue(), workflow === "anima" ? "12" : "50");
      assert.equal(await page.locator("#settings-project-cfg").inputValue(), workflow === "anima" ? "1" : "3");
      assert.equal(await page.locator("#settings-project-width").inputValue(), workflow === "anima" ? "576" : "1024");
      assert.equal(await page.locator("#settings-project-height").inputValue(), workflow === "anima" ? "864" : "1536");
      const prompt = workflow === "anima" ? "still_life, red_cube" : JSON.stringify({ summary: { caption: "red cube {artist}" }, items: [] });
      await page.locator("#settings-project-name").fill(`${workflow} ${viewport.width} ${Date.now()}`);
      await page.locator("#settings-case-prompt-0").fill(prompt);
      if (workflow === "moss_sft") {
        await page.locator("#settings-project-steps").fill("27");
        await page.locator("#settings-project-pipeline").selectOption("moss_base");
        await page.locator("#settings-project-pipeline").selectOption("moss_sft");
        assert.equal(await page.locator("#settings-project-steps").inputValue(), "27");
        assert.equal(await page.locator("#settings-case-prompt-0").inputValue(), prompt);
      }
      const projectLoras = page.locator('[data-settings-component^="lora:"][data-settings-policy="enabled"]');
      assert.deepEqual(await projectLoras.evaluateAll(inputs => inputs.map(input => input.dataset.settingsComponent)), [expectedComponent]);
      await projectLoras.check();
      const savedResponse = page.waitForResponse(response => response.url().endsWith("/api/style-projects") && response.request().method() === "POST");
      await page.locator('form.settings-form button[type="submit"]').click();
      const savedProject = await savedResponse;
      assert.equal(savedProject.status(), 201, await savedProject.text());
      const saved = await savedProject.json();
      assert.equal(saved.settings.pipelineIdentifier, workflow);
      await expect(page.locator('form.settings-form button[type="submit"]')).toBeEnabled();
      await page.goto(`${verificationBaseUrl}/style#generation`);
      await page.locator('.page-heading [data-generation-action="open-generator"]').click();
      await page.getByText("직접 조합 지정", { exact: true }).click();
      await page.locator('[data-generation-action="prepare"]').click();
      await expect(page.locator(".generation-component")).toHaveCount(2);
      assert.deepEqual(await page.locator("[data-generation-component]").evaluateAll(inputs =>
        inputs.map(input => input.dataset.generationComponent)), [expectedComponent, expectedComponent]);
      const comparisonButtonsDisabled = await page.evaluate(() => {
        const buttonStates = [];
        const container = document.createElement("div");
        for (const name of ["first", "second", "third", "fourth"]) {
          container.innerHTML = persistentComponentDifferenceRow({ identifier: `lora:${name}.safetensors`, name, kind: "LoRA", differenceKind: "A에만 있음", firstStrength: 0.5 });
          buttonStates.push(container.querySelector("button").disabled);
        }
        return buttonStates;
      });
      assert.deepEqual(comparisonButtonsDisabled, workflow === "anima" ? [false, true, true, true] : [true, false, true, true]);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await page.screenshot({ path: path.join(evidenceDirectory, `style-lora-filter-${workflow}-${viewport.width}.png`), fullPage: true });
      if (workflow === "moss_sft") {
        const planResponse = await context.request.post(`${verificationBaseUrl}/api/style-projects/${saved.identifier}/generation-plans`, { data: {
          expectedRevision: saved.revision, operationIdentifier: `browser-model-lock-plan-${Date.now()}`,
          combinations: [{ components: [{ identifier: expectedComponent, strength: 0.6 }] }],
        } });
        assert.equal(planResponse.status(), 201, await planResponse.text());
        const plan = await planResponse.json();
        const submitted = await context.request.post(`${verificationBaseUrl}/api/style-projects/${saved.identifier}/generation-plans/${plan.planIdentifier}/submit`,
          { data: { operationIdentifier: `browser-model-lock-submit-${Date.now()}` } });
        assert.equal(submitted.status(), 200, await submitted.text());
        await page.goto(`${verificationBaseUrl}/style#project-settings`);
        await page.reload();
        await expect(page.locator("#settings-project-pipeline")).toBeDisabled();
      }
    }
    assert.deepEqual(pageErrors, []);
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
    console.log("Passed: Style Anima/MOSS Base/SFT defaults, global selection, project save, custom input preservation and LoRA filters on desktop/mobile.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
