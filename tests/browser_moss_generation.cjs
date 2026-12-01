/** MOSS 두 모델의 독립 선택과 세 Prompt 형식·공통 태그·LoRA UI를 검증합니다. */
const assert = require("node:assert/strict");
const filesystem = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { createPromptFixtures, createPromptHandler } = require("./browser_prompt_manager.cjs");

const evidenceDirectory = path.resolve(__dirname, "../runtime/verification/moss-integration-20261201");
const classifiedLoras = [
  { name: "example.safetensors", base_model: "MOSS Image", model_family: "moss", compatible_workflows: ["moss_base", "moss_sft"] },
  { name: "anima-example.safetensors", base_model: "Anima", model_family: "anima", compatible_workflows: ["anima"] },
  { name: "motion.safetensors", base_model: "MiniMax H3", model_family: "minimax_h3", compatible_workflows: ["minimax_h3"] },
  { name: "unclassified.safetensors", base_model: "Unknown", model_family: null, compatible_workflows: [] },
];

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
      response = { files: classifiedLoras.map(entry => entry.name), catalog: classifiedLoras, profiles: [
        { name: "example.safetensors", workflow: "moss_base", settings: { strength: 0.4, clip_strength: 0 } },
        { name: "example.safetensors", workflow: "moss_sft", settings: { strength: 0.8, clip_strength: 0 } },
      ] };
    } else if (requestPath === "/api/loras/presets") {
      response = [{
        preset_id: "anima-combination", name: "Anima 조합", workflow: "anima",
        loras: [{ name: "anima-example.safetensors", strength: 0.65, clip_strength: 0.25 }],
      }, {
        preset_id: "invalid-anima-combination", name: "다른 모델이 섞인 과거 조합", workflow: "anima",
        loras: [{ name: "example.safetensors", strength: 0.5, clip_strength: 0.5 }],
      }];
    } else if (requestPath === "/api/job-folders") {
      response = {
        items: [{ folder_id: "image-comparison", name: "모델 비교", path: "모델 비교", parent_id: null,
          path_ids: ["image-comparison"], depth: 1, job_count: 0, descendant_folder_count: 0 }],
        total_count: 0, unassigned_count: 0,
      };
    } else if (requestPath === "/api/batches") {
      const payload = request.postDataJSON();
      assert.ok(payload.loras.every(lora => classifiedLoras.some(entry => entry.name === lora.name && entry.compatible_workflows.includes(payload.workflow))));
      submissions.push(payload);
      response = { job_id: "verified-job", request_ids: ["request-one", "request-two"], job_count: 1 };
    } else {
      return baseHandler(route);
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(response) });
  };
}

/** 실제 생성 폼의 입력과 태그·LoRA 선택을 읽어 전환 전후를 비교합니다. */
async function readImageGenerationInputs(page) {
  const fieldIdentifiers = [
    "generate-anima-prompt", "generate-negative", "generate-count", "anima-aspect-ratio", "anima-resolution",
    "anima-width", "anima-height", "anima-steps", "anima-cfg", "job-description", "job-history-folder",
  ];
  return page.evaluate((fieldIdentifiers) => {
    const fieldValues = {};
    for (const identifier of fieldIdentifiers) {
      fieldValues[identifier] = document.getElementById(identifier).value;
    }
    const selectedTagIdentifiers = [];
    for (const checkbox of document.querySelectorAll("[data-select-tag]:checked")) {
      selectedTagIdentifiers.push(checkbox.dataset.selectTag);
    }
    return { fieldValues, selectedTagIdentifiers };
  }, fieldIdentifiers);
}

/** 세 이미지 모델의 모든 전환 방향에서 수정값과 실제 제출 내용이 유지되는지 확인합니다. */
async function verifyImageWorkflowInputPreservation(page, submissions) {
  const imageWorkflows = ["anima", "moss_base", "moss_sft"];
  await page.locator("#generate-workflow").selectOption("anima");
  assert.equal(await page.locator('#generate-lora-preset option[value="invalid-anima-combination"]').isDisabled(), true);
  await page.locator("#generate-preset").selectOption("portrait");
  await page.locator("#generate-lora-preset").selectOption("anima-combination");
  const promptText = "[QUALITY], still_life, red_cube\n-----\n[QUALITY]. A blue sphere on a wooden table.";
  await page.locator("#generate-anima-prompt").fill(promptText);
  await page.locator("#generate-negative").fill("blur, [QUALITY]");
  await page.locator('[data-select-tag="quality-tag"]').check();
  await page.locator("#anima-aspect-ratio").selectOption("custom");
  await page.locator("#anima-width").fill("1280");
  await page.locator("#anima-height").fill("896");
  await page.locator("#anima-steps").fill("31");
  await page.locator("#anima-cfg").fill("2.2");
  await page.locator("#generate-count").fill("7");
  await page.locator("#job-description").fill("모델 전환 보존 검증");
  await page.locator("#job-history-folder").selectOption("image-comparison");
  await page.locator('[data-lora-field="strength"]').fill("0.55");
  await page.locator('[data-lora-field="clip_strength"]').fill("0.15");
  const expectedInputs = await readImageGenerationInputs(page);

  for (const sourceWorkflow of imageWorkflows) {
    await page.locator("#generate-workflow").selectOption(sourceWorkflow);
    for (const targetWorkflow of imageWorkflows) {
      if (sourceWorkflow === targetWorkflow) continue;
      while (await page.locator("#selected-loras [data-remove-lora]").count()) {
        await page.locator("#selected-loras [data-remove-lora]").first().click();
      }
      const sourceLoraName = sourceWorkflow === "anima" ? "anima-example.safetensors" : "example.safetensors";
      await page.locator("#available-loras").selectOption(sourceLoraName);
      await page.locator("#add-lora-button").click();
      await page.locator('[data-lora-field="strength"]').fill("0.55");
      await page.locator('[data-lora-field="clip_strength"]').fill("0.15");
      await page.locator("#generate-workflow").selectOption(targetWorkflow);
      assert.deepEqual(await readImageGenerationInputs(page), expectedInputs, `${sourceWorkflow} → ${targetWorkflow}`);
      assert.equal(await page.locator("#generate-preset").inputValue(), "");
      assert.equal(await page.locator("#generate-lora-preset").inputValue(), "");
      assert.equal(await page.locator("#generate-count").isDisabled(), false);
      const previousSubmissionCount = submissions.length;
      await page.locator("#submit-button").click();
      await page.waitForFunction(() => !document.getElementById("submit-button").disabled);
      assert.equal(submissions.length, previousSubmissionCount + 1);
      const payload = submissions.at(-1);
      assert.equal(payload.workflow, targetWorkflow);
      assert.deepEqual(payload.body, { prompt: promptText, negative: "blur, [QUALITY]" });
      const { seed: generatedSeed, ...submittedSettings } = payload.settings;
      assert.deepEqual(submittedSettings, { width: 1280, height: 896, steps: 31, cfg: 2.2 });
      assert.ok(Number.isInteger(generatedSeed));
      assert.equal(payload.count, 7);
      assert.equal(payload.description, "모델 전환 보존 검증");
      assert.equal(payload.folder_id, "image-comparison");
      assert.deepEqual(payload.selected_tag_ids, ["quality-tag"]);
      const expectedLoras = sourceWorkflow !== "anima" && targetWorkflow !== "anima"
        ? [{ name: "example.safetensors", strength: 0.55, clip_strength: 0.15 }] : [];
      assert.deepEqual(payload.loras.map(lora => ({ name: lora.name, strength: lora.strength, clip_strength: lora.clip_strength })), expectedLoras);
      assert.equal(payload.prompt_preset_id, null);
      assert.equal(payload.lora_preset_id, null);
      await page.locator("#generate-workflow").selectOption(sourceWorkflow);
    }
  }

  await page.locator("#generate-workflow").selectOption("minimax_h3");
  assert.deepEqual(await page.locator('#available-loras option:not([value=""])').evaluateAll(options => options.map(option => option.value)), ["motion.safetensors"]);
  assert.equal(await page.locator("#generate-minimax-prompt").inputValue(), "");
  assert.equal(await page.locator("#selected-loras [data-lora-field]").count(), 0);
  await page.locator("#generate-workflow").selectOption("moss_sft");
  assert.equal(await page.locator("#generate-anima-prompt").inputValue(), "");
  assert.equal(await page.locator("#generate-negative").inputValue(), "");
  assert.equal(await page.locator("#anima-steps").inputValue(), "50");
  assert.equal(await page.locator("#anima-cfg").inputValue(), "3");
  await page.locator('[data-view="lora-presets"]:visible').click();
  await page.locator("#new-lora-preset-button").click();
  for (const workflow of ["anima", "moss_base", "moss_sft", "minimax_h3"]) {
    await page.locator("#lora-preset-workflow").selectOption(workflow);
    const expectedNames = classifiedLoras.filter(entry => entry.compatible_workflows.includes(workflow)).map(entry => entry.name);
    const actualNames = await page.locator('#lora-preset-available-files option:not([value=""])').evaluateAll(options => options.map(option => option.value));
    assert.deepEqual(actualNames, expectedNames);
  }
  await page.locator('[data-view="generate"]:visible').click();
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
      await page.locator("#generate-workflow").selectOption("minimax_h3");
      await page.locator("#generate-workflow").selectOption(workflow);
      assert.deepEqual(await page.locator('#available-loras option:not([value=""])').evaluateAll(options => options.map(option => option.value)), ["example.safetensors"]);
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
    await verifyImageWorkflowInputPreservation(page, submissions);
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
    console.log("Passed: MOSS defaults, prompt formats, all Anima/MOSS switch directions preserving inputs and submissions, MiniMax reset, desktop/mobile.");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
