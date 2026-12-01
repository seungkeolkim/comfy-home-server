"""LoRA metadata의 모델 분류를 Workflow 선택과 실행 검증에서 공유합니다."""

from typing import Any


WORKFLOW_LORA_FAMILIES = {
    "anima": "anima", "moss_base": "moss", "moss_sft": "moss", "minimax_h3": "minimax_h3",
}


def lora_model_family(base_model: str | None) -> str | None:
    """Metadata의 알려진 모델 이름만 정규화하며 파일명으로 용도를 추측하지 않습니다."""

    normalized_model = str(base_model or "").strip().casefold().replace("-", " ").replace("_", " ")
    normalized_model = " ".join(normalized_model.split())
    return {
        "anima": "anima", "moss": "moss", "moss image": "moss",
        "moss image base": "moss", "moss image sft": "moss", "moss base": "moss", "moss sft": "moss",
        "minimax h3": "minimax_h3", "minimaxh3": "minimax_h3",
    }.get(normalized_model)


def build_lora_catalog(file_names: list[str], metadata_by_name: dict[str, dict]) -> list[dict[str, Any]]:
    """현재 설치된 파일에 metadata 분류와 적용 가능한 Workflow 목록을 붙입니다."""

    catalog = []
    for file_name in file_names:
        metadata = metadata_by_name.get(file_name.replace("\\", "/"), {})
        base_model = str(metadata.get("base_model") or "")
        model_family = lora_model_family(base_model)
        compatible_workflows = []
        for workflow, workflow_family in WORKFLOW_LORA_FAMILIES.items():
            if model_family == workflow_family:
                compatible_workflows.append(workflow)
        catalog.append({
            "name": file_name, "base_model": base_model, "model_family": model_family,
            "compatible_workflows": compatible_workflows,
        })
    return catalog


def validate_workflow_loras(workflow: str, selected_loras: list[dict], catalog: list[dict]) -> None:
    """설치 여부와 모델 용도를 검사해 잘못되거나 미분류된 LoRA의 실행을 막습니다."""

    catalog_by_name = {entry["name"].replace("\\", "/"): entry for entry in catalog}
    for selected_lora in selected_loras:
        file_name = str(selected_lora.get("name", ""))
        entry = catalog_by_name.get(file_name.replace("\\", "/"))
        if entry is None:
            raise ValueError(f"ComfyUI에서 LoRA 파일을 찾을 수 없습니다: {file_name}")
        if not entry.get("model_family"):
            raise ValueError(f"LoRA의 모델 용도를 확인할 수 없습니다: {file_name}")
        if WORKFLOW_LORA_FAMILIES.get(workflow) != entry["model_family"]:
            raise ValueError(f"선택한 Workflow와 LoRA 모델이 다릅니다: {file_name} ({entry['base_model']})")
