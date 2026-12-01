"""기존 공통 Negative Prompt를 개별 Prompt로 옮기고 평가 조건을 비교합니다."""

from pydantic import BaseModel


STYLE_NEGATIVE_PROMPT_MAX_LENGTH = 6001


def individual_negative_prompt_cases(prompt_cases: list, common_negative: str = "") -> list:
    """공통 값을 앞에 합쳐 실제 입력 내용을 보존하고 원본 Case는 변경하지 않습니다."""

    if not isinstance(common_negative, str) or len(common_negative) > 3000:
        raise ValueError("기존 공통 Negative Prompt는 3000자 이하의 문자열이어야 합니다.")
    normalized_cases = []
    for prompt_case in prompt_cases:
        if isinstance(prompt_case, BaseModel):
            prompt_case = prompt_case.model_dump()
        if not isinstance(prompt_case, dict):
            normalized_cases.append(prompt_case)
            continue
        negative_prompt = prompt_case.get("negativePrompt", "")
        if not isinstance(negative_prompt, str):
            raise ValueError("개별 Negative Prompt는 문자열이어야 합니다.")
        merged_negative = "\n".join(part for part in (common_negative, negative_prompt) if part)
        normalized_cases.append({**prompt_case, "negativePrompt": merged_negative})
    return normalized_cases


def normalize_style_project_negatives(settings: dict) -> dict:
    """과거 설정을 개별 Negative 형식으로 읽고 새 API에서는 공통 필드를 제거합니다."""

    normalized_settings = dict(settings)
    common_negative = normalized_settings.pop("negativePrompt", "")
    if isinstance(normalized_settings.get("promptCases"), list):
        normalized_settings["promptCases"] = individual_negative_prompt_cases(normalized_settings["promptCases"], common_negative)
    return normalized_settings


def normalize_style_contract_negatives(contract: dict) -> dict:
    """과거 평가 Snapshot을 수정하지 않고 실제 개별 Negative 기준으로 비교합니다."""

    normalized_contract = dict(contract)
    common_negative = normalized_contract.pop("negative_prompt", "")
    normalized_contract["prompt_cases"] = individual_negative_prompt_cases(normalized_contract["prompt_cases"], common_negative)
    return normalized_contract
