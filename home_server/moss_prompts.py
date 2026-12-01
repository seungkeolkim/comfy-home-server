"""MOSS의 일반 Prompt와 JSON Layout Prompt에 공통 태그와 Wildcard를 적용합니다."""

from __future__ import annotations

import json
import random
import re
from typing import Any

from .tag_builder import anima_negative_prompt, anima_prompt, resolve_tag_text


def parse_moss_json_prompt(prompt_text: str) -> dict | list | None:
    """JSON 입력을 구분하며 일반 태그와 중괄호 Wildcard는 문자열로 유지합니다."""

    stripped_prompt = prompt_text.lstrip()
    if not stripped_prompt.startswith(("{", "[")):
        return None
    try:
        parsed_prompt = json.loads(prompt_text)
    except json.JSONDecodeError as exception:
        if re.match(r'^\{\s*"', stripped_prompt):
            raise ValueError("MOSS JSON Prompt 형식이 올바르지 않습니다.") from exception
        return None
    return parsed_prompt if isinstance(parsed_prompt, (dict, list)) else None


def replace_moss_prompt_marker(prompt_text: str, marker: str, replacement: str) -> str:
    """일반 Prompt나 JSON 문자열 값의 슬롯만 치환하며 키와 좌표를 보존합니다."""

    parsed_prompt = parse_moss_json_prompt(prompt_text)
    if parsed_prompt is None:
        return prompt_text.replace(marker, replacement)

    def replace_json_value(value: Any) -> Any:
        """작가 태그의 인용부호와 괄호를 JSON 문자열로 안전하게 저장합니다."""

        if isinstance(value, str):
            return value.replace(marker, replacement)
        if isinstance(value, list):
            return [replace_json_value(item) for item in value]
        if isinstance(value, dict):
            return {key: replace_json_value(item) for key, item in value.items()}
        return value

    replaced_prompt = replace_json_value(parsed_prompt)
    if replaced_prompt == parsed_prompt:
        return prompt_text
    return json.dumps(replaced_prompt, ensure_ascii=False)


def resolve_moss_prompts(
    body: dict[str, Any], selected_tags: list[dict[str, Any]], seed: int,
) -> tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]:
    """JSON 문자열 값의 태그만 치환하고 일반 Prompt에는 기존 태그 규칙을 적용합니다."""

    prompt_text = anima_prompt(body)
    random_generator = random.Random(seed)
    parsed_prompt = parse_moss_json_prompt(prompt_text)
    selected_path: list[dict[str, Any]] = []

    def resolve_json_value(value: Any) -> Any:
        """좌표와 키를 유지하며 JSON 안의 문자열에서 태그를 확정합니다."""

        if isinstance(value, str):
            resolved_text, field_path = resolve_tag_text(value, selected_tags, random_generator)
            selected_path.extend(field_path)
            return resolved_text
        if isinstance(value, list):
            return [resolve_json_value(item) for item in value]
        if isinstance(value, dict):
            return {key: resolve_json_value(item) for key, item in value.items()}
        return value

    if parsed_prompt is None:
        prompt_template, selected_path = resolve_tag_text(prompt_text, selected_tags, random_generator)
    else:
        resolved_layout = resolve_json_value(parsed_prompt)
        prompt_template = prompt_text if resolved_layout == parsed_prompt else json.dumps(resolved_layout, ensure_ascii=False)
    negative_template, negative_path = resolve_tag_text(
        anima_negative_prompt(body), selected_tags, random_generator,
    )
    return prompt_template, negative_template, selected_path, negative_path


async def populate_moss_wildcards(comfy_client: Any, prompt_text: str, seed: int) -> str:
    """JSON 문법을 처리기에 보내지 않고 문자열 값 안의 Wildcard만 확장합니다."""

    parsed_prompt = parse_moss_json_prompt(prompt_text)
    if parsed_prompt is None:
        return await comfy_client.populate_wildcards(prompt_text, seed)

    async def populate_json_value(value: Any) -> Any:
        """문자열을 순서대로 확장하고 JSON의 숫자와 계층을 보존합니다."""

        if isinstance(value, str):
            return await comfy_client.populate_wildcards(value, seed)
        if isinstance(value, list):
            resolved_items = []
            for item in value:
                resolved_items.append(await populate_json_value(item))
            return resolved_items
        if isinstance(value, dict):
            resolved_fields = {}
            for key, item in value.items():
                resolved_fields[key] = await populate_json_value(item)
            return resolved_fields
        return value

    populated_layout = await populate_json_value(parsed_prompt)
    if populated_layout == parsed_prompt:
        return prompt_text
    return json.dumps(populated_layout, ensure_ascii=False)
