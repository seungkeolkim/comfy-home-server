/** MOSS 두 모델의 독립 선택과 세 Prompt 형식·공통 태그·LoRA UI를 검증합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { createPromptFixtures, createPromptHandler } = require("./browser_prompt_manager.cjs");

const evidenceDirectory = path.resolve(__dirname, "../runtime/verification/moss-integration-20261201");

/** 기존 Mock에 MOSS별 Preset과 공통 태그 API를 연결합니다. */
function createMossHandler(fixtures, submissions) {
  const baseHandler = createPromptHandler(fixtures);
  return async function handleMossRequest(route) {
    const request = route.request();
    const requestPath = new URL(request.url()).pathname;
    let response;
    if (requestPath === "/api/tags") {
      response = {
        groups: [{ group_id: "quality-group", name: "공통 품질", tag_key: "QUALITY", default_expanded: true }],
        entries: [{ tag_id: "quality-tag", group_id: "quality-group", name: "기존 품질 태그", content: "masterpiece", weight: 1 }],
      };
    } else if (requestPath === "/api/loras") {
      response = { files: ["example.safetensors"], profiles: [
        { name: "example.safetensors", workflow: "moss_base", settings: { strength: 0.4, clip_strength: 0 } },
        { name: "example.safetensors", workflow: "moss_sft", settings: { strength: 0.8, clip_strength: 0 } },
      ] };
    } else if (requestPath === "/api/batches") {
      const payload = request.postDataJSON();
      submissions.push(payload);
      response = { job_id: "verified-job", request_ids: ["request-one", "request-two"], job_count: 1 };
    } else {
      return baseHandler(route);
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(response) });
  };
}

/** Desktop과 Mobile에서 모델별 기본값과 Prompt·태그 입력을 같은 순서로 확인합니다. */
async function verifyMossGeneration(browser, viewport) {
  const fixtures = createPromptFixtures();
  const submissions = [];
  for (const workflow of ["moss_base", "moss_sft"]) {
    const preset = { preset_id: `${workflow}-preset`, name: "같은 이름", workflow, version: 1,
      body: { prompt: "still_life, [QUALITY]", negative: "blur" } };
    fixtures.presets.push(preset);
    fixtures.versions.set(preset.preset_id, [{ version: 1, body: preset.body }]);
  }
  const page = await browser.newPage({ viewport });
  const pageErrors = [];
  page.on("pageerror", error => pageErrors.push(error.message));
  try {
    await page.route("**/*", createMossHandler(fixtures, submissions));
    await page.goto("http://home-server.test/");
    await page.locator('#generate-workflow option[value="moss_sft"]').waitFor({ state: "attached" });
    for (const [workflow, strength] of [["moss_base", "0.4"], ["moss_sft", "0.8"]]) {
      await page.locator("#generate-workflow").selectOption(workflow);
      assert.equal(await page.locator("#anima-steps").inputValue(), "50");
      assert.equal(await page.locator("#anima-cfg").inputValue(), "3");
      assert.equal(await page.locator("#minimax-input-fields").isVisible(), false);
      assert.equal(await page.locator("#generate-count").isDisabled(), false);
      assert.equal(await page.locator('#generate-preset option[value="portrait"]').count(), 0);
      await page.locator("#generate-preset").selectOption(`${workflow}-preset`);
      await page.locator('[data-select-tag="quality-tag"]').check();
      await page.locator("#available-loras").selectOption("example.safetensors");
      await page.locator("#add-lora-button").click();
      assert.equal(await page.locator('[data-lora-field="strength"]').inputValue(), strength);
      assert.equal(await page.locator('[data-lora-field="clip_strength"]').count(), 1);
      assert.equal(await page.locator('[data-lora-field="video_strength"]').count(), 0);
      await page.locator("#generate-count").fill("2");
      const prompts = ["[QUALITY], still_life, red_cube", "[QUALITY]. A red cube beside a blue sphere.",
        JSON.stringify({ summary: { caption: "[QUALITY] 한글 café" }, items: [{ label: "object", caption: "red cube", bbox: [-100, -100, 100, 100] }] }, null, 2)];
      for (const promptText of prompts) {
        await page.locator("#generate-anima-prompt").fill(promptText);
        const previousCount = submissions.length;
        await page.locator("#submit-button").click();
        await page.waitForFunction(() => !document.getElementById("submit-button").disabled);
        assert.equal(submissions.length, previousCount + 1);
        const payload = submissions.at(-1);
        assert.equal(payload.workflow, workflow);
        assert.equal(payload.body.prompt, promptText);
        assert.equal(payload.body.negative, "blur");
        assert.equal(payload.settings.steps, 50);
        assert.equal(payload.settings.cfg, 3);
        assert.equal(payload.count, 2);
        assert.deepEqual(payload.selected_tag_ids, ["quality-tag"]);
        assert.equal(payload.loras[0].clip_strength, 0);
      }
    }
    await page.locator("#generate-workflow").selectOption("anima");
    assert.equal(await page.locator("#anima-steps").inputValue(), "12");
    assert.equal(await page.locator("#anima-cfg").inputValue(), "1");
    await page.locator("#generate-workflow").selectOption("moss_sft");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(pageErrors, []);
    await page.screenshot({ path: path.join(evidenceDirectory, `moss-ui-${viewport.width}.png`), fullPage: true });
  } finally {
    await page.close();
  }
}

/** 두 화면 너비에서 실제 HTML과 JavaScript를 읽어 검증합니다. */
async function main() {
  filesystem.mkdirSync(evidenceDirectory, { recursive: true });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || "msedge", headless: true });
  try {
    await verifyMossGeneration(browser, { width: 1440, height: 1000 });
    await verifyMossGeneration(browser, { width: 390, height: 844 });
    console.log("Passed: MOSS Base/SFT defaults, presets, shared tags, LoRA isolation, three prompt formats, desktop/mobile.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
