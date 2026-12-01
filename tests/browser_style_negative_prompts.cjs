const { chromium } = require('playwright');
const { expect } = require('playwright/test');
const assert = require('node:assert/strict');
const filesystem = require('node:fs');

const verificationBaseUrl = 'http://127.0.0.1:18418';
const artifactDirectory = 'runtime/verification/style-individual-negatives-20261201';

/** 개별 Negative 입력의 실제 저장 응답을 기다립니다. */
async function saveNegativePromptForm(page, method) {
  const responsePromise = page.waitForResponse(response => response.url().includes('/api/style-projects')
    && response.request().method() === method);
  await page.locator('form.settings-form button[type=submit]').click();
  const response = await responsePromise;
  assert.equal(response.status(), method === 'POST' ? 201 : 200, await response.text());
  await expect(page.locator('form.settings-form button[type=submit]')).toBeEnabled();
  return response.json();
}

/** 세 모델의 입력·초안·재접속과 이전 Session의 공통 Negative 변환을 검증합니다. */
async function verifyIndividualStyleNegatives() {
  filesystem.mkdirSync(artifactDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  const browserErrors = [];
  const savedProjects = [];
  try {
    const context = await browser.newContext();
    const loginResponse = await context.request.post(`${verificationBaseUrl}/api/login`, { data: { password: 'test' } });
    assert.equal(loginResponse.status(), 200);
    const page = await context.newPage();
    page.on('pageerror', error => browserErrors.push(error.message));
    await page.setViewportSize({ width: 1440, height: 1000 });
    for (const workflowIdentifier of ['anima', 'moss_base', 'moss_sft']) {
      await page.goto(`${verificationBaseUrl}/style#create`);
      await page.reload();
      await expect(page.locator('#persistent-project-form')).toBeVisible();
      await expect(page.locator('#settings-negative-prompt')).toHaveCount(0);
      await page.locator('#settings-project-pipeline').selectOption(workflowIdentifier);
      await page.locator('#settings-project-name').fill(`개별 Negative ${workflowIdentifier} ${Date.now()}`);
      await page.locator('#settings-case-prompt-0').fill('red cube');
      await page.locator('#settings-case-negative-0').fill('blurry, bad shape\nlow quality');
      await page.locator('[data-settings-action=add-prompt]').click();
      await expect(page.locator('#settings-case-negative-1')).toHaveValue('');
      await page.locator('#settings-case-prompt-1').fill('blue sphere');
      await page.locator('#settings-case-negative-1').fill('text, watermark');
      const alternateWorkflow = workflowIdentifier === 'anima' ? 'moss_sft' : 'anima';
      await page.locator('#settings-project-pipeline').selectOption(alternateWorkflow);
      await page.locator('#settings-project-pipeline').selectOption(workflowIdentifier);
      await expect(page.locator('#settings-case-negative-0')).toHaveValue('blurry, bad shape\nlow quality');
      await expect(page.locator('#settings-case-negative-1')).toHaveValue('text, watermark');
      await page.locator('[data-settings-action=add-prompt]').click();
      await expect(page.locator('#settings-case-negative-2')).toHaveValue('');
      await page.locator('[data-settings-action=remove-prompt][data-case="2"]').click();
      const createdProject = await saveNegativePromptForm(page, 'POST');
      assert.equal(createdProject.settings.pipelineIdentifier, workflowIdentifier);
      assert.equal(Object.hasOwn(createdProject.settings, 'negativePrompt'), false);
      assert.deepEqual(createdProject.settings.promptCases.map(promptCase => promptCase.negativePrompt),
        ['blurry, bad shape\nlow quality', 'text, watermark']);
      await page.goto(`${verificationBaseUrl}/style#project-settings`);
      await page.reload();
      await expect(page.locator('#settings-case-negative-0')).toHaveValue('blurry, bad shape\nlow quality');
      await page.locator('#settings-case-negative-0').fill('unsaved negative\n<special> & "quoted"');
      await page.reload();
      await expect(page.locator('#settings-case-negative-0')).toHaveValue('unsaved negative\n<special> & "quoted"');
      await page.locator('#settings-case-negative-1').fill('');
      const editedProject = await saveNegativePromptForm(page, 'PUT');
      assert.notEqual(editedProject.evaluationIdentifier, createdProject.evaluationIdentifier);
      assert.equal(editedProject.settings.promptCases[1].negativePrompt, '');
      savedProjects.push({ identifier: editedProject.identifier, workflow: workflowIdentifier });
      await page.reload();
      await expect(page.locator('#settings-case-negative-1')).toHaveValue('');
    }
    for (const width of [390, 1440]) {
      await page.setViewportSize({ width, height: 1000 });
      await expect(page.locator('#settings-case-negative-0')).toBeVisible();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.screenshot({ path: `${artifactDirectory}/individual-negative-${width}.png`, fullPage: true });
    }
    await page.evaluate(() => {
      const sessionKey = 'comfy-home-style-workspace-session-v1';
      const storedSession = JSON.parse(sessionStorage.getItem(sessionKey));
      storedSession.creationSettings = structuredClone(settingsPreviewDraft('project'));
      storedSession.creationSettings.name = '이전 공통 Negative 초안';
      storedSession.creationSettings.negativePrompt = 'legacy common';
      storedSession.creationSettings.promptCases[0].negativePrompt = 'first local';
      storedSession.creationSettings.promptCases[1].negativePrompt = '';
      storedSession.screen = 'create';
      sessionStorage.setItem(sessionKey, JSON.stringify(storedSession));
    });
    await page.goto(`${verificationBaseUrl}/style?legacy-draft=1#create`);
    for (let reloadIndex = 0; reloadIndex < 2; reloadIndex += 1) {
      await expect(page.locator('#settings-case-negative-0')).toHaveValue('legacy common\nfirst local');
      await expect(page.locator('#settings-case-negative-1')).toHaveValue('legacy common');
      assert.equal(await page.evaluate(() => Object.hasOwn(settingsPreviewDraft('project'), 'negativePrompt')), false);
      await page.reload();
    }
    await page.locator('[data-settings-action=add-prompt]').click();
    await expect(page.locator('#settings-case-negative-2')).toHaveValue('');
    await page.goto(`${verificationBaseUrl}/style-preview#project-settings`);
    await expect(page.locator('#settings-case-negative-0')).toBeVisible();
    await expect(page.locator('#settings-negative-prompt')).toHaveCount(0);
    assert.deepEqual(browserErrors, []);
    filesystem.writeFileSync(`${artifactDirectory}/browser-results.json`, JSON.stringify({
      savedProjects, widths: [390, 1440], unsavedDraftPreserved: true,
      legacySessionMigratedOnce: true, emptyNegativeSaved: true, browserErrors,
    }, null, 2));
    console.log('Individual StyleLab Negative Prompt Browser verification passed');
  } finally {
    await browser.close();
  }
}

verifyIndividualStyleNegatives().catch(error => { console.error(error); process.exitCode = 1; });
