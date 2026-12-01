"""MOSS 스타일 프로젝트의 모델·Prompt·출력·LoRA 조합·Fork·진화를 검증합니다."""

import copy
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from home_server.style_projects import ProjectSettings, encode_snapshot
from home_server.style_generation import ARTIST_INSERTION_MARKER, compose_artist_prompt
from home_server.moss_prompts import replace_moss_prompt_marker
from test_application import create_processing_test_app
from test_lora_compatibility import ClassifiedLoraClient
from test_style_evolution import prepare_evolution, submit_existing_plan, wait_for_plan
from test_style_generation import submit_and_wait
from test_style_voting import read_selection


class MossStyleComfyClient(ClassifiedLoraClient):
    """모델 metadata와 임시 PNG를 제공하며 JSON 전체의 Wildcard 재확장을 거부합니다."""

    def __init__(self) -> None:
        """등록된 MOSS 파일을 실제 테스트 PNG 저장에 사용합니다."""

        super().__init__()
        self.complete_submissions = True

    async def populate_wildcards(self, prompt: str, seed: int) -> str:
        """문자열 값만 확장하고 JSON 문법이 처리기에 들어오면 실패합니다."""

        assert not prompt.lstrip().startswith('{"')
        self.wildcard_prompts.append((prompt, seed))
        return prompt.replace("{morning|night}", "morning")


def moss_project_settings(workflow_identifier: str, prompt_text: str) -> dict:
    """GPU 없이도 adapter와 JSON 메타데이터를 확인할 수 있는 작은 프로젝트를 만듭니다."""

    return {
        "name": workflow_identifier + " style", "pipelineIdentifier": workflow_identifier,
        "width": 64, "height": 96, "steps": 3,
        "promptCases": [{"identifier": "still-life", "name": "정물", "prompt": prompt_text}],
        "negativePrompt": "blur", "artistMaximumCount": 1, "loraMinimumCount": 1, "loraMaximumCount": 1,
        "componentPolicies": {
            "lora:second.safetensors": {"enabled": True, "minimumStrength": 0.2, "maximumStrength": 0.9},
            'artist:artist_"quoted"': {"enabled": True, "minimumStrength": 0.4, "maximumStrength": 0.8},
        },
    }


@pytest.mark.parametrize("workflow_identifier", ["moss_base", "moss_sft"])
def test_moss_style_defaults_match_registered_model(workflow_identifier: str) -> None:
    """옵션을 생략한 API 프로젝트에도 MOSS 기본값을 적용하고 개별 덮어쓰기를 유지합니다."""

    settings = ProjectSettings(name="MOSS defaults", pipelineIdentifier=workflow_identifier,
                               promptCases=[{"identifier": "one", "name": "정물", "prompt": "still_life"}])
    assert (settings.width, settings.height, settings.steps, settings.cfg) == (1024, 1536, 50, 3)
    changed = ProjectSettings(**{**settings.model_dump(), "steps": 28, "cfg": 2.2})
    assert changed.steps == 28 and changed.cfg == 2.2


@pytest.mark.parametrize("explicit_slot", [True, False])
def test_json_artist_insertion_preserves_keys_quotes_and_coordinates(explicit_slot: bool) -> None:
    """JSON 작가 슬롯과 기본 caption 삽입이 키·인용부호·좌표를 손상하지 않습니다."""

    original = {"{artist}": "original key", "summary": {"caption": "red cube {artist}" if explicit_slot else "red cube"},
                "items": [{"bbox": [-256, -448, 256, -64]}]}
    protected = replace_moss_prompt_marker(json.dumps(original), "{artist}", ARTIST_INSERTION_MARKER)
    resolved = compose_artist_prompt(protected, [{"identifier": 'artist:artist_"quoted"', "strength": 0.7}], "moss_base")
    layout = json.loads(resolved)
    assert layout["{artist}"] == "original key"
    assert layout["items"] == original["items"]
    assert '(@artist "quoted":0.7)' in layout["summary"]["caption"]
    assert ARTIST_INSERTION_MARKER not in layout["summary"]["caption"]


@pytest.mark.parametrize("workflow_identifier", ["moss_base", "moss_sft"])
@pytest.mark.parametrize("prompt_format", ["tags", "natural", "json"])
def test_moss_style_generates_and_registers_model_specific_results(tmp_path: Path, workflow_identifier: str, prompt_format: str) -> None:
    """실제 저장·계획·adapter·PNG·출력 Catalog·LoRA 등록·Fork를 모델별로 연결합니다."""

    fake = MossStyleComfyClient()
    application = create_processing_test_app(tmp_path, fake)
    server = application.state.home_server
    fake.output_directory = server.config.comfy_output_directory
    prompt_text = "still_life, {morning|night}, {artist}"
    if prompt_format == "natural":
        prompt_text = "A still life under {morning|night} light, in the style of {artist}."
    elif prompt_format == "json":
        prompt_text = json.dumps({"summary": {"caption": "red cube, {morning|night}, {artist}"},
                                  "items": [{"caption": "blue sphere", "bbox": [-256, -448, 256, -64]}]})
    settings = moss_project_settings(workflow_identifier, prompt_text)
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        created = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex})
        created.raise_for_status()
        project = created.json()
        plan_input = {"expectedRevision": project["revision"], "operationIdentifier": uuid.uuid4().hex,
                      "combinations": [{"components": [{"identifier": "lora:second.safetensors", "strength": 0.6},
                                                       {"identifier": 'artist:artist_"quoted"', "strength": 0.7}]}]}
        plan, job, results = submit_and_wait(client, project, plan_input)
        assert len(fake.submissions) == 1
        graph, metadata = fake.submissions[0]
        assert graph["3"]["inputs"]["value"] == metadata["home_server_request"]["prompt"]
        assert graph["5"]["inputs"]["loras"]["__value__"][0]["clipStrength"] == 1
        assert graph["24"]["inputs"]["cfg"] == 3
        assert "{artist}" not in graph["3"]["inputs"]["value"]
        assert '(@artist "quoted":0.7)' in graph["3"]["inputs"]["value"] or prompt_format == "json"
        if prompt_format == "json":
            layout = json.loads(graph["3"]["inputs"]["value"])
            assert layout["items"][0]["bbox"] == [-256, -448, 256, -64]
            assert '(@artist "quoted":0.7)' in layout["summary"]["caption"]
        expected_model = f"moss_image_{'base' if workflow_identifier == 'moss_base' else 'sft'}_int8_convrot.safetensors"
        assert graph["1"]["inputs"]["unet_name"] == expected_model
        job_detail = client.get(f"/api/jobs/{job['jobIdentifier']}").json()
        assert job_detail["workflow"] == workflow_identifier
        outputs = client.get("/api/outputs", params={"include_style": True, "job_id": job["jobIdentifier"]}).json()
        assert len(outputs["files"]) == 1
        assert Path(expected_model).stem in outputs["files"][0]["path"]
        candidate_identifier = plan["candidates"][0]["identifier"]
        registration = client.put(f"/api/style-projects/{project['identifier']}/candidates/{candidate_identifier}/lora-preset", json={"isRegistered": True})
        registration.raise_for_status()
        presets = client.get("/api/loras/presets").json()
        assert presets[0]["workflow"] == workflow_identifier
        assert presets[0]["loras"] == [{"name": "second.safetensors", "strength": 0.6, "clip_strength": 1}]
        options = client.get(f"/api/style-projects/{project['identifier']}/fork-options").json()
        snapshot = options["snapshots"][0]
        fork = client.post(f"/api/style-projects/{project['identifier']}/forks", json={
            "name": "MOSS fork", "operationIdentifier": uuid.uuid4().hex,
            "sourceSnapshotIdentifier": snapshot["identifier"], "expectedSnapshotRevision": snapshot["revision"],
        })
        fork.raise_for_status()
        assert fork.json()["settings"]["pipelineIdentifier"] == workflow_identifier
        assert fork.json()["candidateCount"] == 0
        changed = copy.deepcopy(project["settings"])
        changed["pipelineIdentifier"] = "moss_sft" if workflow_identifier == "moss_base" else "moss_base"
        rejected = client.put(f"/api/style-projects/{project['identifier']}", json={
            "settings": changed, "operationIdentifier": uuid.uuid4().hex, "expectedRevision": project["revision"],
        })
        assert rejected.status_code == 422, rejected.text
        assert len(fake.submissions) == 1


@pytest.mark.parametrize("workflow_identifier", ["moss_base", "moss_sft"])
def test_moss_style_evolution_uses_frozen_workflow(tmp_path: Path, workflow_identifier: str) -> None:
    """MOSS 부모와 자녀가 같은 모델·Prompt·LoRA 정책으로 생성됩니다."""

    fake = MossStyleComfyClient()
    application = create_processing_test_app(tmp_path, fake)
    server = application.state.home_server
    fake.output_directory = server.config.comfy_output_directory
    settings = moss_project_settings(workflow_identifier, "still_life")
    settings["componentPolicies"].pop('artist:artist_"quoted"')
    settings["artistMaximumCount"] = 0
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        created = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex})
        created.raise_for_status()
        project = created.json()
        endpoint = f"/api/style-projects/{project['identifier']}"
        response = client.post(endpoint + "/random-generation-plans", json={"expectedRevision": project["revision"],
                               "operationIdentifier": uuid.uuid4().hex, "combinationCount": 10})
        response.raise_for_status()
        parents = response.json()
        submit_existing_plan(client, project, parents)
        wait_for_plan(client, project, parents)
        read_selection(client, project)
        with server.database._connect() as connection:
            _, arena = server.style_voting.load_arena(connection, project["identifier"], project["evaluationIdentifier"])
            for index, candidate in enumerate(parents["candidates"]):
                arena["statistics"][candidate["identifier"]].update(rating=10000 + index * 100, matches=3, wins=2, placed=True)
            arena.update(match=None, placement=None)
            connection.execute("UPDATE style_voting_arenas SET state_json=?,revision=revision+1 WHERE evaluation_id=?",
                               (encode_snapshot(arena), project["evaluationIdentifier"]))
        children = prepare_evolution(client, project, child_count=2)
        submit_existing_plan(client, project, children)
        wait_for_plan(client, project, children)
        assert len(fake.submissions) == 12
        assert all(graph["1"]["inputs"]["unet_name"].startswith(f"moss_image_{'base' if workflow_identifier == 'moss_base' else 'sft'}_")
                   for graph, _ in fake.submissions)


def test_model_can_change_before_first_submission_and_keeps_old_snapshot(tmp_path: Path) -> None:
    """아직 생성하지 않은 프로젝트의 모델 변경은 새 Workflow Snapshot을 만듭니다."""

    application = create_processing_test_app(tmp_path, MossStyleComfyClient())
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        settings = moss_project_settings("moss_base", "still_life")
        created = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex}).json()
        settings["pipelineIdentifier"] = "moss_sft"
        changed = client.put(f"/api/style-projects/{created['identifier']}", json={"settings": settings,
                             "operationIdentifier": uuid.uuid4().hex, "expectedRevision": created["revision"]})
        changed.raise_for_status()
        assert changed.json()["evaluationIdentifier"] != created["evaluationIdentifier"]
        assert changed.json()["storageBinding"]["model_folder"] == "moss_image_sft_int8_convrot"
