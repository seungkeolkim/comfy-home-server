const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const { chromium } = require("playwright");
const { expect } = require("playwright/test");
const { createPromptFixtures, createPromptHandler } = require("./browser_prompt_manager.cjs");

const artifactDirectory = "runtime/verification/negative-prompt-weights-20261201";

/** 실제 입력창에서 가중치와 괄호·줄바꿈을 변환하고 다른 입력과 저장 원본을 보존합니다. */
async function verifyNegativePromptWeights(browser, viewport) {
  const fixtures = createPromptFixtures();
  const originalPresets = structuredClone(fixtures.presets);
  const page = await browser.newPage({ viewport });
  const browserErrors = [];
  const submittedRequests = [];
  page.on("pageerror", error => browserErrors.push(error.message));
  page.on("request", request => {
    if (request.method() === "POST") submittedRequests.push(request.url());
  });
  try {
    await page.route("**/*", createPromptHandler(fixtures));
    await page.goto("http://home-server.test/");
    const negativePromptField = page.locator("#generate-negative");
    const forwardButton = page.getByRole("button", { name: "부정 프롬프트 → NegPip", exact: true });
    const reverseButton = page.getByRole("button", { name: "NegPip → 부정 프롬프트", exact: true });
    await expect(forwardButton).toBeVisible();
    await expect(reverseButton).toBeVisible();
    await page.locator("#generate-preset").selectOption("portrait");
    const originalPositive = await page.locator("#generate-anima-prompt").inputValue();
    const conversionExamples = [
      ["shoes, (socks:1.2)", "(shoes:-1), (socks:-1.2)"],
      [" (shoes:1.0), (socks:+.75) ", " (shoes:-1.0), (socks:-.75) "],
      ["shoes\n(socks:0.65),\n", "(shoes:-1)\n(socks:-0.65),\n"],
      ["(red shoes, blue socks:1.2), hat", "(red shoes, blue socks:-1.2), (hat:-1)"],
      ["shoes\\(red\\), socks\\,blue", "(shoes\\(red\\):-1), (socks\\,blue:-1)"],
      ["[CLOTHES], {shoes, socks|boots}", "([CLOTHES]:-1), ({shoes, socks|boots}:-1)"],
      ["(shoes), (socks:1.2)", "((shoes):-1), (socks:-1.2)"],
      ["", ""],
      ["  ,\n", "  ,\n"],
    ];
    for (const [negativeText, negpipText] of conversionExamples) {
      await negativePromptField.fill(negativeText);
      await forwardButton.click();
      await expect(negativePromptField).toHaveValue(negpipText);
      await forwardButton.click();
      await expect(negativePromptField).toHaveValue(negpipText);
      await reverseButton.click();
      const expectedNegative = negativeText.replace("(shoes:1.0)", "shoes").replace("(socks:+.75)", "(socks:.75)");
      await expect(negativePromptField).toHaveValue(expectedNegative);
      await reverseButton.click();
      await expect(negativePromptField).toHaveValue(expectedNegative);
      await expect(page.locator("#generate-anima-prompt")).toHaveValue(originalPositive);
    }
    await negativePromptField.fill("shoes, (socks:1.2), (hat:-1), (coat:-1.25)");
    await reverseButton.click();
    await expect(negativePromptField).toHaveValue("shoes, (socks:1.2), hat, (coat:1.25)");
    await negativePromptField.fill("shoes, (socks:1.2)");
    await forwardButton.click();
    await expect(page.locator("#generate-prompt-status")).toContainText("수정됨");
    for (const workflow of ["anima", "moss_base", "moss_sft"]) {
      await page.locator("#generate-workflow").selectOption(workflow);
      await expect(forwardButton).toBeVisible();
      await expect(negativePromptField).toHaveValue("(shoes:-1), (socks:-1.2)");
    }
    await reverseButton.click();
    await expect(negativePromptField).toHaveValue("shoes, (socks:1.2)");
    const controlsGeometry = await page.locator('[aria-label="Negative Prompt 가중치 변환"]').evaluate(controls => {
      const bounds = controls.getBoundingClientRect();
      const inputBounds = document.getElementById("generate-negative").getBoundingClientRect();
      return { left: bounds.left, right: bounds.right, top: bounds.top, inputBottom: inputBounds.bottom, width: innerWidth };
    });
    assert.ok(controlsGeometry.top >= controlsGeometry.inputBottom);
    assert.ok(controlsGeometry.left >= 0 && controlsGeometry.right <= controlsGeometry.width);
    await negativePromptField.scrollIntoViewIfNeeded();
    await page.screenshot({ path: `${artifactDirectory}/negative-prompt-buttons-${viewport.width}.png` });
    await page.locator("#generate-workflow").selectOption("minimax_h3");
    await expect(forwardButton).toBeHidden();
    await expect(reverseButton).toBeHidden();
    assert.deepEqual(fixtures.presets, originalPresets);
    assert.deepEqual(submittedRequests, []);
    assert.deepEqual(browserErrors, []);
    return { width: viewport.width, examples: conversionExamples.length, browserErrors };
  } finally {
    await page.close();
  }
}

/** Desktop과 좁은 Mobile에서 동일한 변환과 버튼 배치를 확인합니다. */
async function main() {
  filesystem.mkdirSync(artifactDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  try {
    const results = [];
    for (const viewport of [{ width: 1440, height: 1000 }, { width: 320, height: 844 }]) {
      results.push(await verifyNegativePromptWeights(browser, viewport));
    }
    filesystem.writeFileSync(`${artifactDirectory}/browser-results.json`, JSON.stringify(results, null, 2));
    console.log("Passed: Negative Prompt and NegPip conversion, weighted groups, escapes, newlines, repeated clicks, model switches, desktop/mobile buttons.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
