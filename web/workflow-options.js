"use strict";

const IMAGE_WORKFLOW_OPTIONS = {
  anima: { label: "Anima Turbo V9", width: 1024, height: 1536, steps: 12, cfg: 1 },
  moss_base: { label: "MOSS Base", width: 1024, height: 1536, steps: 50, cfg: 3 },
  moss_sft: { label: "MOSS SFT", width: 1024, height: 1536, steps: 50, cfg: 3 },
};

/** 이미지 생성 모델인지 확인해 공통 입력과 장수 옵션을 사용합니다. */
function isImageWorkflow(workflow) {
  return Object.hasOwn(IMAGE_WORKFLOW_OPTIONS, workflow);
}

/** 생성·Preset·복원 화면에서 지원하는 모델인지 확인합니다. */
function isSupportedWorkflow(workflow) {
  return isImageWorkflow(workflow) || workflow === "minimax_h3";
}

/** 모델별 이름을 생성과 작업 이력에서 같은 표기로 표시합니다. */
function workflowDisplayName(workflow) {
  return IMAGE_WORKFLOW_OPTIONS[workflow]?.label || (workflow === "minimax_h3" ? "MiniMax H3" : workflow);
}

/** 모델을 바꾸거나 과거 입력을 복원할 때 해당 모델의 기본값을 읽습니다. */
function imageWorkflowDefaults(workflow) {
  return IMAGE_WORKFLOW_OPTIONS[workflow] || IMAGE_WORKFLOW_OPTIONS.anima;
}

// 일반 생성과 스타일 구성에서 같은 해상도 후보를 사용합니다.
const ANIMA_RESOLUTIONS = {
  "16:9": [[1024, 576], [1280, 720], [1536, 864]],
  "3:2": [[864, 576], [1152, 768], [1536, 1024]],
  "4:3": [[1024, 768], [1280, 960], [1536, 1152]],
  "1:1": [[768, 768], [1024, 1024], [1280, 1280]],
  "3:4": [[768, 1024], [960, 1280], [1152, 1536]],
  "2:3": [[576, 864], [768, 1152], [1024, 1536]],
  "9:16": [[576, 1024], [720, 1280], [864, 1536]],
};

const ANIMA_ASPECT_RATIO_OPTIONS = [
  { value: "16:9", label: "16:9 · 가로" },
  { value: "3:2", label: "3:2 · 가로" },
  { value: "4:3", label: "4:3 · 가로" },
  { value: "1:1", label: "1:1 · 정사각형" },
  { value: "3:4", label: "3:4 · 세로" },
  { value: "2:3", label: "2:3 · 세로" },
  { value: "9:16", label: "9:16 · 세로" },
  { value: "custom", label: "사용자 지정" },
];
