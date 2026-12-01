"""스타일 구성에서 사용하는 이미지 모델의 등록 정보와 기본값을 공유합니다."""

from pathlib import Path
from typing import Literal

from .workflows import load_workflows


StyleWorkflowIdentifier = Literal["anima", "moss_base", "moss_sft"]

STYLE_WORKFLOW_OPTIONS = {
    "anima": {"name": "Anima", "adapter_version": "anima-current-v1", "width": 576, "height": 864, "steps": 12, "cfg": 1},
    "moss_base": {"name": "MOSS Base", "adapter_version": "moss-current-v1", "width": 1024, "height": 1536, "steps": 50, "cfg": 3},
    "moss_sft": {"name": "MOSS SFT", "adapter_version": "moss-current-v1", "width": 1024, "height": 1536, "steps": 50, "cfg": 3},
}


def style_workflow_defaults(workflow_identifier: str) -> dict:
    """모델별 생성 기본값을 기존 프로젝트 설정과 독립된 사본으로 반환합니다."""

    options = STYLE_WORKFLOW_OPTIONS.get(workflow_identifier)
    if options is None:
        raise ValueError("스타일 구성에서 지원하지 않는 Workflow입니다.")
    defaults = {field: options[field] for field in ("width", "height", "steps", "cfg")}
    return {**defaults, "aspectRatio": "2:3"}


def registered_style_workflows(workflow_directory: Path) -> list[dict]:
    """실제 Workflow의 모델 파일명과 해당 모델의 기본값을 화면에 제공합니다."""

    workflows = []
    for identifier, options in STYLE_WORKFLOW_OPTIONS.items():
        api_workflow, _ = load_workflows(workflow_directory, identifier)
        workflows.append({
            "identifier": identifier, "name": options["name"], "outputKind": "image",
            "modelIdentifier": api_workflow["1"]["inputs"]["unet_name"],
            "supportedSettings": ["width", "height", "steps", "cfg"],
            "defaultSettings": style_workflow_defaults(identifier),
        })
    return workflows
