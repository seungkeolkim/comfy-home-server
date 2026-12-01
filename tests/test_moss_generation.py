"""MOSS 두 모델의 생성·태그·JSON·Preset 독립성과 결과물 등록을 검증합니다."""

import asyncio
import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from home_server.moss_prompts import populate_moss_wildcards, resolve_moss_prompts
from home_server.workflows import load_workflows, prepare_moss
from test_application import FakeComfyClient, create_processing_test_app, wait_for_job_status
from test_submission_worker import wait_for_admission


MOSS_WORKFLOWS = ("moss_base", "moss_sft")


class MossComfyClient(FakeComfyClient):
    """JSON 구조가 Wildcard 처리기로 전달되는 오류를 실제 요청 경계에서 검출합니다."""

    def __init__(self) -> None:
        """MOSS 전용 파일의 metadata를 설정합니다."""

        super().__init__()
        self.lora_base_models["example.safetensors"] = "MOSS Image"

    async def populate_wildcards(self, prompt: str, seed: int) -> str:
        """문자열 안의 선택지만 확장하며 JSON 전체를 처리하면 실패합니다."""

        assert not prompt.lstrip().startswith('{"')
        assert not prompt.lstrip().startswith('{\n')
        self.wildcard_prompts.append(prompt)
        return prompt.replace("{sunny|cloudy}", "sunny")


def create_shared_moss_tag(client: TestClient) -> str:
    """모델 구분 없이 기존 공통 태그 API로 인용부호가 있는 항목을 만듭니다."""

    group = client.post('/api/tags/groups', json={"name": "Shared scene", "tag_key": "SCENE"})
    group.raise_for_status()
    entry = client.post('/api/tags/entries', json={
        "group_id": group.json()["group_id"], "name": "Morning", "weight": 1,
        "content": 'a "red cube" under {sunny|cloudy} skies',
    })
    entry.raise_for_status()
    return entry.json()["tag_id"]


@pytest.mark.parametrize("workflow_name", MOSS_WORKFLOWS)
@pytest.mark.parametrize("prompt_format", ["tags", "natural", "json"])
def test_moss_submits_each_prompt_format_with_shared_tags(
    tmp_path: Path, workflow_name: str, prompt_format: str,
) -> None:
    """양쪽 모델이 공통 태그를 확정하고 적절한 기본값과 원문 node로 제출합니다."""

    fake_comfy = MossComfyClient()
    application = create_processing_test_app(tmp_path, fake_comfy)
    with TestClient(application) as client:
        client.post('/api/login', json={"password": "test"}).raise_for_status()
        tag_identifier = create_shared_moss_tag(client)
        prompt_text = "masterpiece, still_life, [SCENE]"
        if prompt_format == "natural":
            prompt_text = "An editorial photograph of [SCENE]."
        elif prompt_format == "json":
            prompt_text = json.dumps({
                "summary": {"caption": "[SCENE]"},
                "items": [{"label": "object", "caption": "[SCENE]", "bbox": [-256, -448, 256, -64]}],
                "bbox_coord_space": "abs_centralized", "bbox_format": "yxyx",
            }, ensure_ascii=False, indent=2)
        submission = client.post('/api/batches', json={
            "workflow": workflow_name, "body": {"prompt": prompt_text, "negative": "blur, [SCENE]"},
            "selected_tag_ids": [tag_identifier], "count": 2,
            "loras": [{"name": "example.safetensors", "strength": 0.6, "clip_strength": 0}],
        })
        assert submission.status_code == 200, submission.text
        job = wait_for_admission(client, submission.json()["job_id"])
        assert job["workflow"] == workflow_name
        assert len(fake_comfy.submissions) == 2
        for graph, metadata in fake_comfy.submissions:
            resolved = metadata["home_server_request"]
            assert '[SCENE]' not in resolved["prompt"]
            assert '"red cube"' in resolved["prompt"] or '\\"red cube\\"' in resolved["prompt"]
            assert '{sunny|cloudy}' not in resolved["prompt"]
            assert resolved["negative"] == 'blur, a "red cube" under sunny skies'
            assert graph["3"]["inputs"]["value"] == resolved["prompt"]
            assert graph["4"]["inputs"]["value"] == resolved["negative"]
            assert graph["24"]["inputs"]["steps"] == resolved["settings"]["steps"] == 50
            assert graph["24"]["inputs"]["cfg"] == 3
            assert graph["51"]["inputs"]["value"] == 1
            assert graph["13"]["inputs"]["path"] == f"from_home_server/{workflow_name}"
            assert graph["5"]["inputs"]["loras"]["__value__"][0]["clipStrength"] == 0
            assert graph["1"]["inputs"]["unet_name"] == f"moss_image_{'base' if workflow_name == 'moss_base' else 'sft'}_int8_convrot.safetensors"
            if prompt_format == "json":
                layout = json.loads(resolved["prompt"])
                assert layout["items"][0]["bbox"] == [-256, -448, 256, -64]
                assert layout["summary"]["caption"] == 'a "red cube" under sunny skies'
        for submission_index in range(1, 3):
            output_directory = application.state.home_server.config.managed_output_directory / workflow_name
            output_directory.mkdir(parents=True, exist_ok=True)
            filename = f"result-{submission_index}.png"
            Image.new("RGB", (16, 16)).save(output_directory / filename)
            fake_comfy.history_records[f"prompt-{submission_index}"] = {
                "status": {"status_str": "success", "completed": True},
                "outputs": {"13": {"images": [{"type": "output", "subfolder": f"from_home_server/{workflow_name}", "filename": filename}]}},
            }
        completed_job = wait_for_job_status(client, submission.json()["job_id"], "completed")
        assert all(request["status"] == "completed" for request in completed_job["requests"])
        outputs = client.get('/api/outputs', params={"job_id": completed_job["job_id"]}).json()
        assert len(outputs["files"]) == 2


def test_moss_json_without_expansions_preserves_original_text() -> None:
    """공백·개행·Unicode를 포함한 완성 JSON은 변경 없이 보존합니다."""

    original_prompt = '  {\n "summary": {"caption": "한글 café"}, "items": []\n}\n'
    positive, negative, selected_path, negative_path = resolve_moss_prompts({"prompt": original_prompt}, [], 42)
    assert positive == original_prompt
    assert negative == ""
    assert selected_path == negative_path == []
    assert asyncio.run(populate_moss_wildcards(MossComfyClient(), positive, 42)) == original_prompt


def test_moss_presets_and_lora_defaults_are_separate_models(tmp_path: Path) -> None:
    """동일 이름의 Prompt와 LoRA 조합도 Base/SFT별로 독립 저장합니다."""

    application = create_processing_test_app(tmp_path, MossComfyClient())
    with TestClient(application) as client:
        client.post('/api/login', json={"password": "test"}).raise_for_status()
        for workflow_name, strength in (("moss_base", 0.4), ("moss_sft", 0.8)):
            preset = client.post('/api/presets', json={"workflow": workflow_name, "name": "Same name", "body": {"prompt": "still_life", "negative": "blur"}})
            preset.raise_for_status()
            combination = client.post('/api/loras/presets', json={"workflow": workflow_name, "name": "Same name", "loras": [{"name": "example.safetensors", "strength": strength, "clip_strength": 0}]})
            combination.raise_for_status()
            profile = client.post('/api/loras/profiles', json={"workflow": workflow_name, "name": "example.safetensors", "strength": strength})
            profile.raise_for_status()
        assert {preset["workflow"] for preset in client.get('/api/presets').json()} == set(MOSS_WORKFLOWS)
        combinations = client.get('/api/loras/presets').json()
        assert {preset["workflow"] for preset in combinations} == set(MOSS_WORKFLOWS)
        assert all(preset["loras"][0]["clip_strength"] == 0 for preset in combinations)


@pytest.mark.parametrize("workflow_name", MOSS_WORKFLOWS)
def test_moss_rejects_invalid_json_and_dimensions_before_saving(tmp_path: Path, workflow_name: str) -> None:
    """잘못된 JSON과 해상도를 거부하고 생성 요청을 남기지 않습니다."""

    fake_comfy = MossComfyClient()
    application = create_processing_test_app(tmp_path, fake_comfy)
    with TestClient(application) as client:
        client.post('/api/login', json={"password": "test"}).raise_for_status()
        for body, settings in (({"prompt": '{"summary":'}, {}), ({"prompt": "still_life"}, {"width": 1025})):
            response = client.post('/api/batches', json={"workflow": workflow_name, "body": body, "settings": settings})
            assert response.status_code == 422, response.text
        assert not fake_comfy.submissions
        assert client.get('/api/jobs').json()["total"] == 0


@pytest.mark.parametrize("workflow_name", MOSS_WORKFLOWS)
def test_moss_adapter_preserves_templates_and_request_overrides(workflow_name: str) -> None:
    """요청별 설정과 LoRA를 실행 및 PNG Workflow에 반영하고 원본은 보존합니다."""

    workflow_directory = Path(__file__).resolve().parents[1] / 'data/workflows'
    api_workflow, ui_workflow = load_workflows(workflow_directory, workflow_name)
    original_api = copy.deepcopy(api_workflow)
    original_ui = copy.deepcopy(ui_workflow)
    prompt_text = '{"summary":{"caption":"한글 café"},"items":[]}'
    request, metadata = prepare_moss(
        api_workflow, ui_workflow, prompt_text, "blur", {"width": 768, "height": 1024, "steps": 28, "cfg": 2.75, "seed": 77},
        [{"name": "example.safetensors", "strength": 0.6, "clip_strength": 0}], f'from_home_server/{workflow_name}/%time_%seed',
    )
    assert request['24']['inputs']['steps'] == 28
    assert request['24']['inputs']['cfg'] == 2.75
    assert request['24']['inputs']['seed'] == 77
    assert request['45']['inputs']['value'] == 768
    assert request['48']['inputs']['value'] == 1024
    assert next(node for node in metadata['nodes'] if node['id'] == 3)['widgets_values_named']['value'] == prompt_text
    assert next(node for node in metadata['nodes'] if node['id'] == 5)['widgets_values_named']['loras'][0]['clipStrength'] == '0'
    assert api_workflow == original_api
    assert ui_workflow == original_ui
